"""pygserver's 3D side (our extension; the reference server has none): the world file, the UDP
endpoint's guards, pairing, the relay between links and the text channel.

Everything runs in memory with an injected clock: a fake datagram transport, our client
``Link3D`` from reborn_protocol for the far end, fake TCP players.
"""
import asyncio
import json
import math
import os
from typing import Dict, List, Tuple
from unittest.mock import AsyncMock

import pytest

link3d = pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import ControlObject, GhostCreated, GhostDeleted, Link3D, LinkState, oob  # noqa: E402
from reborn_protocol.link3d.server_handshake import challenge_digest, time_bucket  # noqa: E402

from pygserver.config import ServerConfig  # noqa: E402
from pygserver.protocol.constants import PLTYPE  # noqa: E402
from pygserver.world3d import active_world3d  # noqa: E402
from pygserver.world3d import udp as udp_mod  # noqa: E402
from pygserver.world3d.config3d import World3DError, parse_world3d  # noqa: E402
from pygserver.world3d.udp import Endpoint3D  # noqa: E402
from pygserver.world3d.world3d import World3D  # noqa: E402

SECRET = b"k" * 32

FLAT_WORLD = {
    "sun": {}, "sky": {},
    "objects": [{"name": "Crate", "position": [4, 8, 1]}, {"name": "Lamp", "position": [-4, 8, 1]}],
    "spawn": [0, 0, 1],
}


class FakePlayer:
    """The parts of pygserver.player.Player the 3D side reads."""

    def __init__(self, pid, account, ip="127.0.0.1", connection_type=PLTYPE.CLIENT3):
        self.id = pid
        self.account_name = account
        self.nickname = account
        self.chat = ""
        self.logged_in = True
        self.connected = True
        self.connection_type = connection_type
        self.remote_ip = ip
        self.is_muted = False
        self.x, self.y = 30.0, 30.5
        self.weapons = ["Bow"]
        self._handle_flag_set = AsyncMock()
        self._handle_trigger_action = AsyncMock()
        self._dispatch_trigger_action = AsyncMock()

    def has_weapon(self, name):
        return name in self.weapons


class FakeServer:
    def __init__(self, max_players=100):
        self.players: Dict[int, FakePlayer] = {}
        self.config = ServerConfig(max_players=max_players)

    def login(self, world, pid, account, password="pw", ip="127.0.0.1", **kw):
        p = FakePlayer(pid, account, ip, **kw)
        self.players[pid] = p
        world.remember_login(p, password)
        return p


class FakeTransport:
    def __init__(self):
        self.sent: List[Tuple[bytes, Tuple[str, int]]] = []

    def sendto(self, data, addr):
        self.sent.append((bytes(data), addr))

    def close(self):
        pass


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def make_world(definition=None, max_players=100):
    clock = Clock()
    server = FakeServer(max_players)
    d = definition or parse_world3d(json.dumps(FLAT_WORLD))
    world = World3D(server, d, clock=clock)
    ep = Endpoint3D(world, clock=clock, secret=SECRET)
    tr = FakeTransport()
    ep.connection_made(tr)
    return clock, server, world, ep, tr


def connect_request(addr, now, account="alice", password="pw", sequence=0x400, digest=None):
    if digest is None:
        digest = challenge_digest(SECRET, addr, time_bucket(now))
    return oob.encode_connect_request(sequence, digest, oob.GAME_STRING, 24, password, (account, ""))


class Pump:
    """Link3D clients against the endpoint, stepped in 50 ms ticks."""

    def __init__(self, clock, ep, tr):
        self.clock, self.ep, self.tr = clock, ep, tr
        self.clients: Dict[Tuple[str, int], Link3D] = {}
        self.events: Dict[Tuple[str, int], list] = {}

    def add(self, addr, account, password="pw"):
        c = Link3D(account, password=password)
        c.start(self.clock.t)
        self.clients[addr] = c
        self.events[addr] = []
        return c

    async def step(self, dt=0.05):
        self.clock.t = round(self.clock.t + dt, 6)
        now = self.clock.t
        for addr, c in self.clients.items():
            for d in c.poll(now):
                self.ep.receive(d, addr, now)
        await self.ep.tick(now)
        out, self.tr.sent = self.tr.sent, []
        for data, addr in out:
            c = self.clients.get(addr)
            if c is not None:
                c.datagram_received(data, now)
        for addr, c in self.clients.items():
            self.events[addr] += c.drain_events()

    async def run(self, seconds, until=None):
        end = self.clock.t + seconds
        while self.clock.t < end:
            await self.step()
            if until is not None and until():
                return


A1 = ("127.0.0.1", 40001)
A2 = ("127.0.0.1", 40002)


# -- the world file -------------------------------------------------------------------------


def test_example_world_in_the_server_template_loads():
    from pygserver.world3d.config3d import load_world3d
    root = os.path.join(os.path.dirname(__file__), "..")
    config = ServerConfig(base_dir=root, enable3d=True)
    path = config.resolve_world3d_path()
    assert path is not None
    d = load_world3d(path)
    assert d.scene.terrain is not None and d.scene.sun is not None and d.scene.sky is not None
    names = [o.name for o in d.scene.objects]
    assert len(names) >= 12 and {"Tower", "Signpost", "CrateA"} <= set(names) and len(set(names)) == len(names)
    assert all(o.shape for o in d.scene.objects) and d.scene.player_shape == "figure.3ds"
    assert d.heights_info == b"grass\nsand\nrock\ndirt\nstone\n"
    assert len(d.scene.terrain.compile().chunks) == 256


def test_generated_hills_are_the_same_every_load():
    spec = dict(FLAT_WORLD, terrain={"generator": {"type": "hills", "seed": 3}, "squaresize": 4,
                                     "materials": ["grass"]})
    a = parse_world3d(json.dumps(spec)).scene.terrain.heights
    b = parse_world3d(json.dumps(spec)).scene.terrain.heights
    assert a == b and len(a) == 256 and all(len(r) == 256 for r in a)


@pytest.mark.parametrize("mutate, message", [
    (lambda w: w.update(spawn="0,0,1"), "spawn"),
    (lambda w: w.update(spawn=[0, 0]), "spawn"),
    (lambda w: w.update(spawn=[0, True, 1]), "spawn"),
    (lambda w: w.update(spawn=[0, 1e300, 1]), "spawn"),
    (lambda w: w.update(extra=1), "unknown"),
    (lambda w: w["objects"].append({"name": "Crate", "position": [0, 0, 0]}), "unique"),
    (lambda w: w["objects"].append({"name": "X", "position": [0, 0, 0], "shape": "../../etc/passwd"}), "bare"),
    (lambda w: w["objects"].append({"name": "X", "position": [0, 0, 0], "skin": "a/b.png"}), "bare"),
    (lambda w: w["objects"].append({"name": "X", "position": [0, 0, 0], "rotation": [0, 0, 0, 1]}), "axis"),
    (lambda w: w["objects"].append({"name": "X\x07", "position": [0, 0, 0]}), "printable"),
    (lambda w: w["objects"].append({"name": "X", "position": [0, 0, 0], "scale": [1, 1, -1]}), "scale"),
    (lambda w: w.update(objects=[{"name": "o%d" % i, "position": [0, 0, 0]} for i in range(1025)]), "at most"),
    (lambda w: w.update(sky={"textures": ["a"] * 5}), "six"),
    (lambda w: w.update(sun={"color": [1, 1, 1]}), "sun color"),
    (lambda w: w.update(terrain={"squaresize": 8, "materials": ["g"]}), "exactly one"),
    (lambda w: w.update(terrain={"generator": {"type": "hills", "seed": 1}, "squaresize": 0,
                                 "materials": ["g"]}), "squaresize"),
    (lambda w: w.update(terrain={"generator": {"type": "hills", "seed": 1}, "squaresize": 2 ** 31 - 1,
                                 "materials": ["g"]}), "squaresize"),
    (lambda w: w.update(terrain={"generator": {"type": "hills", "seed": 1}, "squaresize": 8,
                                 "materials": ["../g"]}), "bare"),
    (lambda w: w.update(terrain={"generator": {"type": "hills", "seed": 1}, "squaresize": 8,
                                 "materials": ["g"] * 32}), "materials"),
    (lambda w: w.update(terrain={"generator": {"type": "noise", "seed": 1}, "squaresize": 8,
                                 "materials": ["g"]}), "hills"),
    (lambda w: w.update(terrain={"heightmap": [[0] * 256] * 255, "squaresize": 8, "materials": ["g"]}), "256 rows"),
    (lambda w: w.update(terrain={"heightmap": [[0] * 256] * 255 + [[0] * 100000], "squaresize": 8,
                                 "materials": ["g"]}), "row 255"),
    (lambda w: w.update(terrain={"heightmap": [[0] * 256] * 100000, "squaresize": 8, "materials": ["g"]}), "256 rows"),
    (lambda w: w.update(terrain={"heightmap": [[0] * 256] * 255 + [[0] * 255 + ["1"]], "squaresize": 8,
                                 "materials": ["g"]}), "number"),
    (lambda w: w.update(terrain={"heightmap": [[0] * 256] * 255 + [[0] * 255 + [5000]], "squaresize": 8,
                                 "materials": ["g"]}), "heightmap"),
    (lambda w: w.update(spawn=[5000, 0, 1], terrain={"generator": {"type": "hills", "seed": 1}, "squaresize": 8,
                                                     "materials": ["g"]}), "outside"),
])
def test_hostile_world_files_are_refused(mutate, message):
    w = json.loads(json.dumps(FLAT_WORLD))
    mutate(w)
    with pytest.raises(World3DError, match=message):
        parse_world3d(json.dumps(w))


@pytest.mark.parametrize("text", [
    '{"spawn": [0, 0, NaN]}', '{"spawn": [0, 0, Infinity]}', '{"spawn": [0, 0, -Infinity]}',
    '[' * 100000, '{"spawn": [0, 0, 1' + '0' * 5000 + ']}', 'not json', '[]', '"x"',
])
def test_non_finite_numbers_deep_nesting_and_junk_are_refused(text):
    with pytest.raises(World3DError):
        parse_world3d(text)


def test_world_file_path_is_confined_to_the_server_directory(tmp_path):
    root = tmp_path / "srv"
    (root / "config").mkdir(parents=True)
    (root / "config" / "world3d.json").write_text(json.dumps(FLAT_WORLD))
    (tmp_path / "outside.json").write_text(json.dumps(FLAT_WORLD))
    (root / "config" / "link.json").symlink_to(tmp_path / "outside.json")
    ok = ServerConfig(base_dir=str(root))
    assert ok.resolve_world3d_path() == (root / "config" / "world3d.json").resolve()
    for name in ("../outside.json", str(tmp_path / "outside.json"), "config/link.json", "config",
                 "config/missing.json", "", "config\\..\\..\\outside.json", "a\0b"):
        assert ServerConfig(base_dir=str(root), world3dfile=name).resolve_world3d_path() is None, name


def test_enable3d_options_parse_and_default_off(tmp_path):
    assert ServerConfig().enable3d is False and ServerConfig().world3dfile == "config/world3d.json"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "serveroptions.txt").write_text("enable3d = true\nworld3dfile = config/w.json\n")
    c = ServerConfig.from_server_dir(str(tmp_path))
    assert c.enable3d is True and c.world3dfile == "config/w.json"
    assert "enable3d = true" in c.option_lines() and "world3dfile = config/w.json" in c.option_lines()
    off = ServerConfig()
    assert not any("3d" in line for line in off.option_lines())


async def _start_3d(port, host="127.0.0.1"):
    import types
    from pygserver.server import GameServer
    ns = types.SimpleNamespace(config=types.SimpleNamespace(port=port, host=host),
                               world3d=object(), _endpoint3d=None)
    await asyncio.wait_for(GameServer._start_endpoint3d(ns), 10)
    return ns


async def test_serverport_65535_turns_3d_off_instead_of_failing_start():
    ns = await _start_3d(65535)
    assert ns.world3d is None and ns._endpoint3d is None


async def test_any_bind_failure_turns_3d_off(monkeypatch):
    import pygserver.world3d.udp as udp

    for exc in (OSError("in use"), OverflowError("bind(): port must be 0-65535."), ValueError("bad")):
        async def boom(*a, _e=exc, **k):
            raise _e
        monkeypatch.setattr(udp, "open_endpoint", boom)
        ns = await _start_3d(14901)
        assert ns.world3d is None and ns._endpoint3d is None


def test_a_server_with_3d_off_reports_no_world():
    server = FakeServer()
    server.enable3d = False
    server.world3d = object()
    assert active_world3d(server) is None


# -- endpoint guards --------------------------------------------------------------------------


@pytest.mark.parametrize("data", [
    b"", b"\x1a", b"\x1a\x00\x00\x00", b"\x1a\x00\x00\x00\x00\x00", b"\x1c\x00\x00\x00\x00",
    b"\x1e" + b"\x00" * 20, b"\x24" + b"\x00" * 40, b"\x20" + b"\x00" * 10, b"\x02" * 30,
    b"\x1a" * (1501),
])
def test_malformed_out_of_band_packets_draw_no_reply(data):
    clock, server, world, ep, tr = make_world()
    ep.receive(data, A1, clock.t)
    assert tr.sent == []
    assert ep.stats.challenges == 0 and ep.stats.accepts == 0


def test_challenges_follow_the_per_ip_bucket():
    clock, server, world, ep, tr = make_world()
    req = oob.encode_challenge_request(7)
    for _ in range(30):
        ep.receive(req, A1, clock.t)
    assert len(tr.sent) == 10 and ep.stats.challenges_limited == 20
    assert all(len(d) == 21 and a == A1 for d, a in tr.sent)
    tr.sent.clear()
    clock.t += 1.0
    for _ in range(30):
        ep.receive(req, ("127.0.0.1", 40009), clock.t)   # same IP, another port: same bucket
    assert len(tr.sent) == 5


def test_challenges_follow_the_global_bucket():
    clock, server, world, ep, tr = make_world()
    req = oob.encode_challenge_request(7)
    for i in range(1000):
        ep.receive(req, ("10.%d.%d.1" % (i // 250, i % 250), 5000), clock.t)
    assert len(tr.sent) == udp_mod.GLOBAL_CHALLENGE_BURST


def test_connect_request_without_our_digest_gets_no_reply():
    clock, server, world, ep, tr = make_world()
    server.login(world, 2, "alice")
    ep.receive(connect_request(A1, clock.t, digest=(1, 2, 3, 4)), A1, clock.t)
    # A digest made for another address is not ours either.
    ep.receive(connect_request(A1, clock.t, digest=challenge_digest(SECRET, A2, time_bucket(clock.t))), A1, clock.t)
    assert tr.sent == [] and not world.sessions and ep.stats.connects_silent == 2


def test_data_packet_from_an_unknown_address_gets_no_reply():
    clock, server, world, ep, tr = make_world()
    for data in (b"\x05\x00\x00\x04\x41\xb8", b"\x01" * 40, b"\xff" * 400):
        ep.receive(data, A1, clock.t)
    assert tr.sent == [] and ep.stats.unknown_data == 3


def test_a_rejectable_request_from_a_challenged_address_hears_the_reason():
    clock, server, world, ep, tr = make_world()
    server.login(world, 2, "alice")
    bad = oob.encode_connect_request(1, challenge_digest(SECRET, A1, time_bucket(clock.t)), "Other", 24, "pw",
                                     ("alice", ""))
    ep.receive(bad, A1, clock.t)
    assert len(tr.sent) == 1 and tr.sent[0][0][0] == oob.CONNECT_REJECT and not world.sessions


def test_connect_before_the_tcp_login_is_silent_then_links_after_it():
    clock, server, world, ep, tr = make_world()
    ep.receive(connect_request(A1, clock.t), A1, clock.t)
    assert tr.sent == [] and not world.sessions
    server.login(world, 2, "alice")
    ep.receive(connect_request(A1, clock.t), A1, clock.t)
    assert len(tr.sent) == 1 and tr.sent[0][0][0] == oob.CONNECT_ACCEPT and len(tr.sent[0][0]) == 276
    assert world.sessions[2].address == A1


@pytest.mark.parametrize("account, ip, password, ok", [
    ("alice", "127.0.0.1", "pw", True),
    ("ALICE", "127.0.0.1", "pw", True),               # account names compare case-insensitively
    ("alice", "::ffff:127.0.0.1", "pw", True),        # the reference's address unwrapping
    ("alice", "127.0.0.2", "pw", False),              # source IP must be the TCP peer's
    ("bob", "127.0.0.1", "pw", False),                # not logged in
    ("alice", "127.0.0.1", "other", False),           # not the password of the TCP login
])
def test_pairing_rules(account, ip, password, ok):
    clock, server, world, ep, tr = make_world()
    server.login(world, 2, "alice", password="pw", ip="127.0.0.1")
    addr = (ip, 40001)
    ep.receive(connect_request(addr, clock.t, account=account, password=password), addr, clock.t)
    assert bool(world.sessions) is ok
    assert (len(tr.sent) == 1) is ok


def test_pairing_needs_exactly_one_logged_in_game_client():
    clock, server, world, ep, tr = make_world()
    server.login(world, 2, "alice")
    server.login(world, 3, "Alice")                          # two sessions of the account from one IP
    ep.receive(connect_request(A1, clock.t), A1, clock.t)
    assert not world.sessions
    del server.players[3]
    server.players[2].logged_in = False                     # not logged in (yet)
    ep.receive(connect_request(A1, clock.t), A1, clock.t)
    assert not world.sessions
    server.players[2].logged_in = True
    server.players[2].connection_type = PLTYPE.RC            # an RC session is never linked
    ep.receive(connect_request(A1, clock.t), A1, clock.t)
    assert not world.sessions and tr.sent == []


def test_at_most_two_links_per_ip_and_the_player_cap_overall():
    clock, server, world, ep, tr = make_world(max_players=3)
    for pid, name in ((2, "a"), (3, "b"), (4, "c")):
        server.login(world, pid, name)
    for i, name in enumerate("abc"):
        addr = ("127.0.0.1", 41000 + i)
        ep.receive(connect_request(addr, clock.t, account=name), addr, clock.t)
    assert sorted(world.sessions) == [2, 3]
    server.login(world, 5, "d", ip="127.0.0.9")
    server.login(world, 6, "e", ip="127.0.0.10")
    for name, ip in (("d", "127.0.0.9"), ("e", "127.0.0.10")):
        addr = (ip, 41000)
        ep.receive(connect_request(addr, clock.t, account=name), addr, clock.t)
    assert sorted(world.sessions) == [2, 3, 5]           # max_players = 3
    assert world.stats.pair_limit == 2


def test_a_repeated_connect_request_gets_the_same_accept_and_no_new_link():
    clock, server, world, ep, tr = make_world()
    server.login(world, 2, "alice")
    ep.receive(connect_request(A1, clock.t), A1, clock.t)
    first = world.sessions[2]
    ep.receive(connect_request(A1, clock.t), A1, clock.t)
    assert world.sessions[2] is first and tr.sent[0][0] == tr.sent[1][0] and world.stats.links_made == 1


def test_per_ip_datagram_budget_drops_and_counts_but_never_bans():
    clock, server, world, ep, tr = make_world()
    junk = b"\x01" * 20
    for _ in range(udp_mod.IP_DATAGRAM_BURST):
        ep.receive(junk, A1, clock.t)
    assert ep.stats.unknown_data == udp_mod.IP_DATAGRAM_BURST and ep.stats.over_ip_budget == 0
    for _ in range(1000):
        ep._rx_this_tick = 0
        ep.receive(junk, A1, clock.t)
    assert ep.stats.over_ip_budget == 1000 and ep.stats.unknown_data == udp_mod.IP_DATAGRAM_BURST
    assert ep._rx_this_tick == 0                      # junk spent none of the per-tick work cap
    ep.receive(oob.encode_challenge_request(1), A1, clock.t)
    assert tr.sent == []                              # same instant: the bucket is empty
    ep.receive(oob.encode_challenge_request(1), ("127.0.0.2", 1), clock.t)
    assert len(tr.sent) == 1                          # other addresses are not affected
    clock.t += 1                                      # no 60 s ban: the bucket refills at once
    ep.receive(oob.encode_challenge_request(1), A1, clock.t)
    assert len(tr.sent) == 2


async def test_a_real_handshake_completes_after_a_spoofed_junk_flood_from_its_ip():
    clock, server, world, ep, tr = make_world()
    server.login(world, 2, "alice")
    server.login(world, 3, "bob")
    pump = Pump(clock, ep, tr)
    for i in range(1000):                             # spoofed junk, any unlinked port of the IP
        ep.receive(b"\x01" * 8 if i % 2 else b"\x1e" + b"\x00" * 40, ("127.0.0.1", 50000 + i % 7), clock.t)
    assert ep.stats.over_ip_budget > 0
    pump.add(A1, "alice")                             # a client on a new port, same IP
    await pump.run(20, until=lambda: _ready(pump, A1))
    assert _ready(pump, A1) and 2 in world.sessions
    for i in range(1000):                             # flooded again, then a second player behind the IP
        ep.receive(b"\x01" * 8, ("127.0.0.1", 51000 + i % 7), clock.t)
    pump.add(A2, "bob")
    await pump.run(20, until=lambda: _ready(pump, A2))
    assert _ready(pump, A2) and sorted(world.sessions) == [2, 3]


def test_a_linked_addresss_challenge_flood_spares_the_ip_bucket_and_draws_few_replies():
    clock, server, world, ep, tr = make_world()
    server.login(world, 2, "alice")
    ep.receive(connect_request(A1, clock.t), A1, clock.t)
    assert 2 in world.sessions
    tr.sent.clear()
    bucket = ep._ip_state("127.0.0.1").challenges
    before = bucket.tokens
    for _ in range(100):
        ep.receive(oob.encode_challenge_request(1), A1, clock.t)
    assert len(tr.sent) <= 2 and ep.stats.challenges_limited_linked >= 98
    assert bucket.tokens == before and ep.stats.challenges_limited == 0
    ep.receive(oob.encode_challenge_request(1), A2, clock.t)       # a NAT mate still gets its answer
    assert len(tr.sent) == 3


async def test_global_receive_budget_per_tick():
    # Requests that cost work (challenge and connect) from addresses without a link are capped
    # per tick; cheap rejections (a data packet from no link) are not charged at all.
    clock, server, world, ep, tr = make_world()
    for i in range(udp_mod.MAX_RX_PER_TICK + 500):
        ep.receive(oob.encode_challenge_request(1), ("10.0.%d.%d" % (i // 250, i % 250), 1), clock.t)
    assert ep.stats.over_tick_budget == 500
    ep.receive(b"\x01" * 8, ("10.9.9.8", 1), clock.t)
    assert ep.stats.over_tick_budget == 500 and ep.stats.unknown_data == 1
    await ep.tick(clock.t)
    ep.receive(oob.encode_challenge_request(1), ("10.9.9.9", 1), clock.t)
    assert ep.stats.over_tick_budget == 500                 # the budget is per tick


def test_tracked_addresses_are_bounded(monkeypatch):
    monkeypatch.setattr(udp_mod, "MAX_TRACKED_IPS", 50)
    clock, server, world, ep, tr = make_world()
    for i in range(500):
        ep.receive(b"\x01", ("10.1.%d.%d" % (i // 250, i % 250), 1), clock.t)
    assert len(ep._ips) == 50


# -- links, relay, lifecycle --------------------------------------------------------------------


def _ready(pump, addr):
    c = pump.clients[addr]
    return c.login_step == 6 and c.control_index >= 0


async def _linked_pair():
    clock, server, world, ep, tr = make_world()
    pump = Pump(clock, ep, tr)
    alice = server.login(world, 2, "alice")
    bob = server.login(world, 3, "bob")
    pump.add(A1, "alice")
    pump.add(A2, "bob")
    await pump.run(20, until=lambda: _ready(pump, A1) and _ready(pump, A2))
    assert _ready(pump, A1) and _ready(pump, A2)
    await pump.run(1.0)
    return clock, server, world, ep, pump, alice, bob


def _names(client):
    return sorted(g.state.name for _, g in client.ghosts.items() if g.class_name == "GameObject")


async def test_two_links_see_each_other_move_chat_and_leave():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    ca, cb = pump.clients[A1], pump.clients[A2]
    assert _names(ca) == ["Crate", "Lamp", "Player_alice", "Player_bob"]
    assert _names(cb) == ["Crate", "Lamp", "Player_alice", "Player_bob"]

    def other(client, name):
        return next(g.state for _, g in client.ghosts.items()
                    if g.class_name == "GameObject" and g.state.name == name)

    ca.set_position((3.0, 4.0, 1.0))
    await pump.run(3, until=lambda: other(cb, "Player_alice").position == (3.0, 4.0, 1.0))
    assert other(cb, "Player_alice").position == (3.0, 4.0, 1.0)
    alice.chat = "hello from tcp"                            # TCP chat shows on the object
    alice.nickname = "Ally"
    await pump.run(3, until=lambda: other(cb, "Player_alice").chat == "hello from tcp")
    st = other(cb, "Player_alice")
    assert st.chat == "hello from tcp" and st.nickname == "Ally"
    # Bob logs out over TCP: his link closes and his object leaves Alice's view.
    world.player_left(bob)
    del server.players[3]
    await pump.run(3, until=lambda: "Player_bob" not in _names(ca))
    assert "Player_bob" not in _names(ca)
    assert any(isinstance(e, GhostDeleted) for e in pump.events[A1])
    await pump.run(1)
    assert cb.state is LinkState.CLOSED and 3 not in world.sessions
    assert world.stats.link_errors == 0 and ep.stats.tick_errors == 0


async def test_moves_are_clamped_to_speed_and_bounds():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    ca = pump.clients[A1]
    s = world.sessions[2]
    start = s.position
    ca.set_position((start[0] + 500.0, start[1], start[2]))     # a teleport attempt
    await pump.run(2, until=lambda: world.stats.moves_clamped > 0)
    assert world.stats.moves_clamped >= 1
    moved = s.position[0] - start[0]
    assert 0 < moved <= 41.0
    # The client is told the clamped transform.
    await pump.run(2)
    own = ca.ghosts[ca.control_index].state.position
    assert abs(own[0] - s.position[0]) < 1e-3
    # Bounds: a flat world without terrain allows +-1024 m.
    for _ in range(80):
        ca.set_position((5000.0, 0.0, 1.0))
        await pump.run(1.0)
    assert s.position[0] <= world.definition.half_extent
    assert all(math.isfinite(c) for c in s.position)


async def test_a_second_link_for_the_same_player_replaces_the_first():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    old = world.sessions[2]
    a3 = ("127.0.0.1", 40003)
    pump.add(a3, "alice")
    await pump.run(20, until=lambda: _ready(pump, a3))
    assert world.sessions[2].address == a3 and old.link.state.name == "CLOSED"
    assert A1 not in world.by_address and world.stats.links_replaced == 1
    await pump.run(1)
    assert pump.clients[A1].state is LinkState.CLOSED
    # Bob sees one Alice, not two.
    assert _names(pump.clients[A2]).count("Player_alice") == 1


async def test_link_close_leaves_the_tcp_session_alone():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    pump.clients[A1].disconnect("bye")
    await pump.run(1, until=lambda: 2 not in world.sessions)
    assert 2 not in world.sessions and server.players[2] is alice and alice.logged_in and alice.connected
    await pump.run(3, until=lambda: "Player_alice" not in _names(pump.clients[A2]))
    assert "Player_alice" not in _names(pump.clients[A2])


async def test_an_exception_in_one_link_closes_that_link_only():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()

    def boom(now):
        raise RuntimeError("bug")

    world.sessions[2].link.poll = boom
    await pump.run(0.5)
    assert 2 not in world.sessions and 3 in world.sessions and world.stats.link_errors == 1
    assert pump.clients[A2].state is LinkState.CONNECTED


async def test_junk_on_a_live_link_is_dropped_and_the_link_survives():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    import random
    rng = random.Random(5)
    for _ in range(150):
        ep.receive(bytes([rng.randrange(256) | 1]) + rng.randbytes(rng.randrange(0, 300)), A1, clock.t)
        clock.t += 0.01
    await pump.run(3)
    assert 2 in world.sessions and pump.clients[A1].state is LinkState.CONNECTED
    assert world.stats.link_errors == 0


async def test_a_spoofed_disconnect_from_another_address_does_nothing():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    seq = world.sessions[2].link.connect_sequence
    ep.receive(oob.encode_disconnect(seq, "x"), ("127.0.0.1", 49999), clock.t)
    await pump.run(0.5)
    assert 2 in world.sessions


async def test_tcp_logout_closes_the_link_with_a_disconnect():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    world.player_left(alice)
    await pump.step()
    assert pump.clients[A1].state is LinkState.CLOSED and 2 not in world.sessions


# -- text channel -------------------------------------------------------------------------------


async def test_text_channel_maps_onto_the_tcp_handlers_of_the_same_player():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    ca = pump.clients[A1]
    for line in ("s quest=1", "t weapon,-Shop,buy,3", "w Bow", "w Bow", "w Sword", "x nothing",
                 "s", "zzzz"):
        ca.send_text_line(line)
    await pump.run(3, until=lambda: alice._dispatch_trigger_action.await_count)
    await pump.run(1)
    alice._handle_flag_set.assert_awaited_once_with(b"quest=1")
    # The weapon kind reaches the serverside dispatch as the TCP action text, at the 2D position,
    # without the relay to the level.
    alice._dispatch_trigger_action.assert_awaited_once_with(30.0, 30.5, "serverside,-Shop,buy,3", relay=False)
    alice._handle_trigger_action.assert_not_awaited()
    bob._handle_flag_set.assert_not_awaited()
    bob._dispatch_trigger_action.assert_not_awaited()
    # No weapons3d in this world: a `w` request is ignored (Bow or Sword).
    assert world.text.stats.weapons == 0 and world.text.stats.weapon_requests_ignored == 3
    assert world.text.stats.unknown_lines == 3 + 0           # x nothing, s, zzzz
    from reborn_protocol.link3d import TextChannelMessage
    texts = [e.message for e in pump.events[A1] if isinstance(e, TextChannelMessage)]
    assert texts == []


async def test_a_world_with_terrain_sends_its_material_names_on_the_text_channel():
    from reborn_protocol.link3d import TextChannelMessage
    spec = dict(FLAT_WORLD, terrain={"generator": {"type": "hills", "seed": 3}, "squaresize": 4,
                                     "materials": ["grass", "sand", "rock"]})
    for definition, expected in ((parse_world3d(json.dumps(spec)), [("setmaterials", b"grass,sand,rock")]),
                                 (None, [])):
        clock, server, world, ep, tr = make_world(definition)
        pump = Pump(clock, ep, tr)
        server.login(world, 2, "alice")
        pump.add(A1, "alice")
        await pump.run(20, until=lambda: _ready(pump, A1))
        await pump.run(1.0)
        texts = [e.message for e in pump.events[A1] if isinstance(e, TextChannelMessage)]
        assert [(m.s2, m.data) for m in texts] == expected


async def test_text_channel_refuses_other_types_and_floods():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    from types import SimpleNamespace
    s = world.sessions[2]
    for s1, s2, s3 in (("", "set", ""), ("weap", "events", ""), ("", "events", "x")):
        await world.text.handle(s, SimpleNamespace(s1=s1, s2=s2, s3=s3, data=b"s a=1"))
    await world.text.handle(s, SimpleNamespace(s1="", s2="events", s3="", data=b"s a=1\n" * 20))
    await world.text.handle(s, SimpleNamespace(s1="", s2="events", s3="", data=b"s " + b"a" * 5000))
    assert world.text.stats.refused == 5 and alice._handle_flag_set.await_count == 0
    for _ in range(50):
        await world.text.handle(s, SimpleNamespace(s1="", s2="events", s3="", data=b"s a=1"))
    # Burst 10: the 20-line message above took one token before it was refused.
    assert alice._handle_flag_set.await_count == 9
    clock.t += 10
    alice.connected = False
    await world.text.handle(s, SimpleNamespace(s1="", s2="events", s3="", data=b"s a=1"))
    assert alice._handle_flag_set.await_count == 9


async def test_muted_player_chat_from_the_3d_object_is_not_relayed():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    from reborn_protocol.link3d.objects import section_bit
    from reborn_protocol.link3d.scene import SceneObject
    from reborn_protocol.link3d.server_link import ClientUpdate
    s = world.sessions[2]
    alice.is_muted = True
    world._on_move(s, ClientUpdate(s.position, section_bit(9), SceneObject("p", chat="spam")), clock.t)
    assert s.chat == ""
    alice.is_muted = False
    world._on_move(s, ClientUpdate(s.position, section_bit(9), SceneObject("p", chat="hi")), clock.t)
    assert s.chat == "hi"


async def test_a_client_chosen_shape_is_not_relayed():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    from reborn_protocol.link3d.objects import section_bit
    from reborn_protocol.link3d.scene import SceneObject
    from reborn_protocol.link3d.server_link import ClientUpdate
    s = world.sessions[2]
    s.link.player.shape = "heights.info"            # what a hostile own-object shape section leaves
    world._on_move(s, ClientUpdate(s.position, section_bit(3), SceneObject("p", shape="heights.info")), clock.t)
    obj = s.scene_object(world.scene.player_shape)
    assert obj.shape == world.scene.player_shape == "" and obj.name == "Player_alice"


# -- review m6s3: floods, relay cost, interest, speed budget -----------------------------------


def _count_link_work(session):
    calls = []
    original = session.link.datagram_received

    def counted(data, now):
        calls.append(now)
        original(data, now)

    session.link.datagram_received = counted
    return calls


async def test_a_spoofed_flood_from_a_linked_ip_leaves_the_link_alone():
    # Junk past the per-IP budget from the player's IP on another port is dropped and counted; it
    # never touches the established link at the exact address.
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    spoof = (A1[0], 40000)
    for _ in range(udp_mod.IP_DATAGRAM_BURST + 205):
        ep.receive(b"\x01" * 8, spoof, clock.t)
    assert ep.stats.over_ip_budget == 205
    await pump.run(35)
    assert 2 in world.sessions and pump.clients[A1].state is LinkState.CONNECTED
    ca, cb = pump.clients[A1], pump.clients[A2]
    ca.set_position((2.0, 3.0, 1.0))

    def seen():
        return any(g.class_name == "GameObject" and g.state.name == "Player_alice"
                   and g.state.position == (2.0, 3.0, 1.0) for _, g in cb.ghosts.items())

    await pump.run(3, until=seen)
    assert seen()


async def test_a_flood_from_a_links_own_address_costs_at_most_the_link_budget():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    session = world.sessions[2]
    calls = _count_link_work(session)
    start = clock.t
    for _ in range(100):                      # 5 s, 400 junk datagrams per 50 ms tick, plus the client
        for _ in range(400):
            ep.receive(b"\x01" * 8, A1, clock.t)
        await pump.step()
    elapsed = clock.t - start
    assert len(calls) <= udp_mod.LINK_DATAGRAM_BURST + udp_mod.LINK_DATAGRAM_RATE * elapsed + 1
    assert ep.stats.over_link_budget > 0
    assert world.sessions.get(2) is session            # never closed on budget alone
    await pump.run(5)
    assert world.sessions.get(2) is session and pump.clients[A1].state is LinkState.CONNECTED


async def test_an_unlinked_flood_does_not_starve_established_links():
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    server.login(world, 4, "carol", ip="127.0.0.2")
    a3 = ("127.0.0.2", 40003)
    pump.add(a3, "carol")
    await pump.run(20, until=lambda: _ready(pump, a3))
    assert _ready(pump, a3)
    sessions = [world.sessions[i] for i in (2, 3, 4)]
    counts = [_count_link_work(s) for s in sessions]
    sent = {A1: 0, A2: 0, a3: 0}
    junk_ip = ("203.0.113.9", 1)
    challenge_src = [("198.51.100.%d" % (i % 250), i) for i in range(udp_mod.MAX_RX_PER_TICK * 3)]
    for _ in range(10):
        # Each tick: a flood from one unlinked source at many times the cap and a challenge flood
        # from many unlinked sources past the unlinked cap, then the three links' own traffic.
        clock.t = round(clock.t + 0.05, 6)
        now = clock.t
        for _ in range(udp_mod.MAX_RX_PER_TICK * 5):
            ep.receive(b"\x01" * 8, junk_ip, now)
        for src in challenge_src:
            ep.receive(oob.encode_challenge_request(1), src, now)
        for addr, c in pump.clients.items():
            for d in c.poll(now):
                ep.receive(d, addr, now)
                sent[addr] += 1
        await ep.tick(now)
        out, pump.tr.sent = pump.tr.sent, []
        for data, addr in out:
            c = pump.clients.get(addr)
            if c is not None:
                c.datagram_received(data, now)
    assert ep.stats.over_tick_budget > 0                    # the unlinked cap did bite
    assert [len(c) for c in counts] == [sent[A1], sent[A2], sent[a3]]
    assert all(n > 0 for n in sent.values())


async def test_relay_cpu_for_100_moving_links_is_bounded():
    import time as _time
    clock, server, world, ep, tr = make_world(max_players=1000)
    for i in range(100):
        addr = ("10.0.%d.%d" % (i // 200, i % 200 + 1), 5000)
        p = server.login(world, i + 1, "p%d" % i, ip=addr[0])
        req = oob.decode_oob(connect_request(addr, clock.t, account="p%d" % i))
        world.attach(p, req, addr, clock.t)
    await world.service(clock.t, 4000)
    t0 = _time.process_time()
    for _ in range(20):
        clock.t += 0.05
        for s in world.sessions.values():
            s.position = (s.position[0] + 0.1, s.position[1], s.position[2])
            s.version += 1
        await world.service(clock.t, 4000)
    spent = _time.process_time() - t0
    assert spent < 0.25, spent
    # Everyone stays inside the radius: each link holds the nearest 64 others.
    assert all(s.link.ghost_count <= len(world.scene.objects) + 1 + 64 + 4 for s in world.sessions.values())


def _far_world(visible):
    w = dict(FLAT_WORLD)
    w["sky"] = {"visibledistance": visible}
    return parse_world3d(json.dumps(w))


async def test_players_outside_the_interest_radius_are_deleted_then_created_again():
    clock, server, world, ep, tr = make_world(_far_world(50))
    pump = Pump(clock, ep, tr)
    server.login(world, 2, "alice")
    server.login(world, 3, "bob")
    pump.add(A1, "alice")
    pump.add(A2, "bob")
    await pump.run(20, until=lambda: _ready(pump, A1) and _ready(pump, A2))
    await pump.run(1.0)
    ca, cb = pump.clients[A1], pump.clients[A2]
    assert "Player_alice" in _names(cb)
    # Alice walks away (the speed budget takes a few seconds for 200 m).
    for _ in range(80):
        ca.set_position((200.0, 0.0, 1.0))
        await pump.run(0.1)
    await pump.run(2, until=lambda: "Player_alice" not in _names(cb))
    assert world.sessions[2].position[0] == 200.0
    assert "Player_alice" not in _names(cb) and "Player_bob" not in _names(ca)
    for _ in range(80):
        ca.set_position((1.0, 0.0, 1.0))
        await pump.run(0.1)
    await pump.run(2, until=lambda: "Player_alice" in _names(cb))
    assert "Player_alice" in _names(cb) and "Player_bob" in _names(ca)


async def test_the_nearest_k_players_are_relayed(monkeypatch):
    from pygserver.world3d import world3d as w3d_mod
    monkeypatch.setattr(w3d_mod, "MAX_RELAYED_PLAYERS", 2)
    clock, server, world, ep, tr = make_world()
    for i in range(5):
        addr = ("10.0.0.%d" % (i + 1), 5000)
        p = server.login(world, i + 1, "p%d" % i, ip=addr[0])
        req = oob.decode_oob(connect_request(addr, clock.t, account="p%d" % i))
        world.attach(p, req, addr, clock.t)
    for i, s in enumerate(world.sessions.values()):
        s.position = (float(i * 10), 0.0, 1.0)
        s.version += 1
    clock.t += 0.2
    await world.service(clock.t, 4000)
    first = world.sessions[1]
    relayed = [pid for pid in range(2, 6) if first.link.ghost_index(("player", pid)) is not None]
    assert relayed == [2, 3]


@pytest.mark.parametrize("per_tick", [1, 5, 50])
async def test_the_speed_budget_does_not_grow_with_updates_per_tick(per_tick):
    from dataclasses import replace
    from reborn_protocol.link3d.server_link import ClientUpdate
    clock, server, world, ep, pump, alice, bob = await _linked_pair()
    s = world.sessions[2]
    p = s.link.player
    now = clock.t
    x0 = s.position[0]
    for _ in range(60):                       # 3 s
        now += 0.05
        for _ in range(per_tick):
            world._on_move(s, ClientUpdate((s.position[0] + 50, s.position[1], s.position[2]), 1, replace(p)), now)
    moved = s.position[0] - x0
    from pygserver.world3d import world3d as w3d_mod
    burst = w3d_mod.MAX_SPEED_MPS * w3d_mod.MAX_SPEED_WINDOW_S + w3d_mod.MOVE_SLACK_M
    assert moved <= w3d_mod.MAX_SPEED_MPS * 3.0 + burst + 1e-6, moved
    assert moved >= w3d_mod.MAX_SPEED_MPS * 3.0 - 1e-6, moved
