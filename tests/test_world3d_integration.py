"""A real GameServer with ``enable3d`` on ephemeral ports: TCP login, then our client Link3D over a
real UDP socket to the control object with all 256 terrain chunks; a TCP logout closes the link."""
import asyncio
import json
import shutil
import socket
import struct
import time
import zlib
from pathlib import Path

import pytest

link3d = pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import Disconnected, Link3D, LinkState, TerrainChunkReceived  # noqa: E402

from pygserver.config import ServerConfig  # noqa: E402
from pygserver.protocol.packet_codec import PacketBuilder  # noqa: E402
from pygserver.server import GameServer  # noqa: E402

LEVEL = Path(__file__).resolve().parent.parent / "levels" / "onlinestartlocal.nw"
WORLD = {
    "terrain": {"generator": {"type": "hills", "seed": 11}, "squaresize": 8, "materials": ["grass", "rock"]},
    "sun": {}, "sky": {},
    "objects": [{"name": "Crate", "position": [4, 8, 30]}],
    "spawn": [0, 0, 30],
}
PLO_SERVERLISTCONNECTED = 190


def _free_port_pair():
    for _ in range(50):
        t = socket.socket()
        t.bind(("127.0.0.1", 0))
        port = t.getsockname()[1]
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            u.bind(("127.0.0.1", port + 1))
        except OSError:
            continue
        finally:
            u.close()
            t.close()
        return port
    pytest.skip("no free TCP/UDP port pair")


def _login_frame(account, password):
    body = (PacketBuilder().write_gchar(5).write_gchar(7).write_string("G3D0311C")
            .write_gstring(account).write_gstring(password).build())
    z = zlib.compress(body)
    return struct.pack(">H", len(z)) + z


class _Udp(asyncio.DatagramProtocol):
    def __init__(self):
        self.inbox = []

    def datagram_received(self, data, addr):
        self.inbox.append(data)


async def _until(cond, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.01)
    return cond()


async def test_tcp_login_then_udp_link_to_the_control_object_with_256_chunks(tmp_path):
    if not LEVEL.is_file():
        pytest.skip("start level missing")
    root = tmp_path / "srv"
    (root / "config").mkdir(parents=True)
    (root / "world").mkdir()
    shutil.copy(LEVEL, root / "world" / LEVEL.name)
    port = _free_port_pair()
    (root / "config" / "serveroptions.txt").write_text(
        "name = test3d\nserverport = %d\nnoverifylogin = true\nenable3d = true\nvillager_count = 0\n" % port)
    (root / "config" / "world3d.json").write_text(json.dumps(WORLD))
    config = ServerConfig.from_server_dir(str(root))
    config.host = "127.0.0.1"
    server = GameServer(config)
    task = asyncio.create_task(server.start())
    writer = transport = None
    try:
        assert await _until(lambda: server.running and server._endpoint3d is not None or task.done(), 20)
        assert not task.done(), task.exception() if task.done() else None

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(_login_frame("tester", "pw"))
        await writer.drain()
        head = await asyncio.wait_for(reader.readexactly(2), 10)
        first = zlib.decompress(await asyncio.wait_for(reader.readexactly(struct.unpack(">H", head)[0]), 10))
        assert bytes([PLO_SERVERLISTCONNECTED + 32]) + b"\n" in first
        assert await _until(lambda: any(p.logged_in for p in server.players.values()), 10)

        loop = asyncio.get_running_loop()
        transport, proto = await loop.create_datagram_endpoint(_Udp, remote_addr=("127.0.0.1", port + 1))
        client = Link3D("tester", password="pw")
        client.start(time.monotonic())
        events = []

        def pump():
            now = time.monotonic()
            inbox, proto.inbox = proto.inbox, []
            for d in inbox:
                client.datagram_received(d, now)
            for d in client.poll(now):
                transport.sendto(d)
            events.extend(client.drain_events())

        async def run(cond, timeout):
            end = time.monotonic() + timeout
            while time.monotonic() < end and not cond():
                pump()
                await asyncio.sleep(0.01)
            return cond()

        chunks = lambda: sum(1 for e in events if isinstance(e, TerrainChunkReceived))  # noqa: E731
        ok = await run(lambda: client.login_step == 6 and client.control_index >= 0 and chunks() == 256, 45)
        assert ok, (client.state, client.login_step, client.control_index, chunks())
        assert client.ghosts[client.control_index].state.name == "Player_tester"
        names = sorted(g.state.name for _, g in client.ghosts.items() if g.class_name == "GameObject")
        assert names == ["Crate", "Player_tester"]
        world = server.world3d
        assert len(world.sessions) == 1 and world.stats.link_errors == 0
        assert server._endpoint3d.stats.tick_errors == 0

        # TCP logout closes the link.
        writer.close()
        writer = None
        assert await run(lambda: client.state is LinkState.CLOSED, 10)
        assert any(isinstance(e, Disconnected) for e in events)
        assert not world.sessions
    finally:
        if transport is not None:
            transport.close()
        if writer is not None:
            writer.close()
        await server.stop()
        try:
            await asyncio.wait_for(task, 10)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            task.cancel()


@pytest.mark.parametrize("udp_taken", [False, True])
async def test_the_list_server_registers_only_after_the_udp_bind(tmp_path, monkeypatch, udp_taken):
    # A server whose UDP bind fails runs and registers as a plain 2D server (no "3 " prefix, the
    # configured HQ level); with the bind made, the 3D entry is registered after it.
    from pygserver.listserver import ServerListClient
    seen = []

    async def record_start(self):
        seen.append((self._advertised_name(), self._effective_hq_level(), self.server._endpoint3d is not None))

    monkeypatch.setattr(ServerListClient, "start", record_start)
    root = tmp_path / "srv"
    (root / "config").mkdir(parents=True)
    (root / "world").mkdir()
    port = _free_port_pair()
    (root / "config" / "serveroptions.txt").write_text(
        "name = test3d\nserverport = %d\nnoverifylogin = true\nenable3d = true\nvillager_count = 0\n" % port)
    (root / "config" / "world3d.json").write_text(json.dumps(WORLD))
    blocker = None
    if udp_taken:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        blocker.bind(("127.0.0.1", port + 1))
    config = ServerConfig.from_server_dir(str(root))
    config.host = "127.0.0.1"
    server = GameServer(config)
    task = asyncio.create_task(server.start())
    try:
        assert await _until(lambda: server.running or task.done(), 20)
        assert not task.done(), task.exception() if task.done() else None
        assert len(seen) == 1
        name, hq, bound = seen[0]
        if udp_taken:
            assert (name, bound) == ("test3d", False) and hq == config.hq_level
            assert server.world3d is None and server._endpoint3d is None
        else:
            assert (name, hq, bound) == ("3 test3d", 4, True)
    finally:
        if blocker is not None:
            blocker.close()
        await server.stop()
        try:
            await asyncio.wait_for(task, 10)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            task.cancel()
