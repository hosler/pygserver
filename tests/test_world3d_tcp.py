"""The TCP and list-server duties of a 3D-enabled server (our extension), and the pin that a server
with ``enable3d`` off sends exactly the bytes it sent before the 3D side existed.

The ``GOLDEN_*`` values were captured from pygserver at 34edec8 (before world3d/) with the same
fixtures; with 3D off nothing may differ.
"""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from pygserver.filesystem import FileSystem
from pygserver.listserver import ServerListClient
from pygserver.player import Player
from pygserver.protocol.packets import build_serverlist_connected

from .test_server_options_1111 import login, make_server

# PlayerClient.cpp:522-529: after the reset, PLO_RPGWINDOW (211 = 179 + 32), PLO_STARTMESSAGE
# (73, empty: no servermessage.html) and the bare PLO_SERVERTEXT (114), spelled out as bytes.
GOLDEN_CLIENT_LOGIN_LEAD = (
    bytes.fromhex("39690ae20a")
    + b'\xd3"Welcome to pygserver.","OpenReborn2 pygserver programmed by the OpenReborn2 contributors."\n'
    + b"\x49\n" + b"\x72\n"
    + bytes.fromhex(
        "4f0ad44f6e6c696e652c417761792c444e442c456174696e672c486964696e672c4e6f20504d732c5250"
        "696e672c5370617272696e672c504b696e670a"))
GOLDEN_REGISTRATION = [bytes.fromhex(h) for h in (
    "3e7079677365727665722d302e312e30",
    "37",
    "362970796773657276657234507974686f6e205265626f726e2053657276657227456e676c6973682f707967736572"
    "7665722d302e312e3034687474703a2f2f7777772e677261616c2e696e2f27312e322e332e342531343930302831302e"
    "302e302e31",
    "3821",
    "3f4c6973747365727665722c73657474696e67732c616c6c6f77656476657273696f6e732c474e5732323132322c47"
    "4e5730313131332c474e5730333031342c474e5731343031352c474e5732383031352c47334431363035332c473344"
    "32323036372c47334431343039372c47334433303037412c47334432353035432c47334430333131432c4733443035"
    "313143",
)]
GOLDEN_FILE_FAILED = {
    "grass": bytes.fromhex("3e67726173730a"),
    "heights.info": bytes.fromhex("3e686569676874732e696e666f0a"),
    "Grass": bytes.fromhex("3e47726173730a"),
}

HEIGHTS_INFO = b"sand\ngrass\nrock\n"


def fake_world3d():
    return SimpleNamespace(definition=SimpleNamespace(heights_info=HEIGHTS_INFO, mod_time=1234),
                           remember_login=MagicMock())


def with_3d(server, on=True):
    server.enable3d = on
    server.world3d = fake_world3d()
    return server


# -- packet 190 ------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["plain", "enable3d false with a world object"])
def test_client_login_lead_is_unchanged_with_3d_off(variant):
    server = make_server(staff=())
    if variant != "plain":
        with_3d(server, on=False)
    player = login(server, "tester", 5)
    assert player.login_service.send_login_response.await_args.args[0] == GOLDEN_CLIENT_LOGIN_LEAD


def test_a_3d_server_sends_packet_190_without_a_list_server():
    server = with_3d(make_server(staff=()))
    player = login(server, "tester", 5)
    lead = player.login_service.send_login_response.await_args.args[0]
    # PLO_SIGNATURE first (Player.cpp:751-753), then 190 where the list server would put it.
    assert lead == GOLDEN_CLIENT_LOGIN_LEAD[:3] + build_serverlist_connected() + GOLDEN_CLIENT_LOGIN_LEAD[3:]
    server.world3d.remember_login.assert_called_once()
    assert server.world3d.remember_login.call_args.args[1] == "pw"


def test_a_3d_server_sends_packet_190_once_with_a_list_server():
    server = with_3d(make_server(staff=()))
    server.listserver = SimpleNamespace(connected=True, add_player=AsyncMock())
    player = login(server, "tester", 5)
    lead = player.login_service.send_login_response.await_args.args[0]
    assert lead.count(build_serverlist_connected()) == 1


# -- list server -----------------------------------------------------------------------------


def _registration(server):
    ls = ServerListClient(server)
    sent = []

    async def cap(data, *a):
        sent.append(data)

    ls._send_packet = cap
    ls._send_packet_raw = cap
    ls.send_players = AsyncMock()
    asyncio.run(ls._send_registration("10.0.0.1", "1.2.3.4"))
    return sent


def test_list_server_registration_is_unchanged_with_3d_off():
    assert _registration(make_server(staff=())) == GOLDEN_REGISTRATION
    assert _registration(with_3d(make_server(staff=()), on=False)) == GOLDEN_REGISTRATION


def test_a_3d_server_advertises_the_3_prefix_and_hq_level_4():
    sent = _registration(with_3d(make_server(staff=())))
    assert sent[2].startswith(b"\x36" + bytes([32 + len("3 pygserver")]) + b"3 pygserver")
    assert sent[2][len("3 pygserver") + 2:] == GOLDEN_REGISTRATION[2][len("pygserver") + 2:]
    assert sent[3] == b"8" + bytes([32 + 4])
    # onlystaff still reports 0 (ServerList.cpp:276-279).
    sent = _registration(with_3d(make_server(staff=(), onlystaff=True)))
    assert sent[3] == b"8" + bytes([32])


# -- file requests ---------------------------------------------------------------------------


@pytest.fixture
def served(tmp_path):
    root = tmp_path / "srv"
    (root / "world").mkdir(parents=True)
    (root / "images").mkdir()
    (root / "accounts").mkdir()
    (root / "world" / "grass.png").write_bytes(b"PNGDATA")
    (root / "images" / "Rock.JPG").write_bytes(b"JPGDATA")
    (root / "world" / "start.nw").write_bytes(b"GLEVNW01")
    (root / "world" / "start.png.nw").write_bytes(b"GLEVNW01")
    (root / "accounts" / "secret.png").write_bytes(b"NO")
    (tmp_path / "outside.png").write_bytes(b"OUTSIDE")
    (root / "world" / "evil.png").symlink_to(tmp_path / "outside.png")
    return root


def _want(server, root, name):
    fs = FileSystem(server, str(root))
    player = Player(server, 3, AsyncMock(), MagicMock())
    player.send_raw = AsyncMock()
    asyncio.run(fs.handle_want_file(player, name))
    return b"".join(c.args[0] for c in player.send_raw.await_args_list)


@pytest.mark.parametrize("name", sorted(GOLDEN_FILE_FAILED))
def test_file_requests_are_unchanged_with_3d_off(served, name):
    for server in (make_server(staff=()), with_3d(make_server(staff=()), on=False)):
        assert _want(server, served, name) == GOLDEN_FILE_FAILED[name]


def test_a_3d_server_answers_a_bare_stem_with_the_image(served):
    server = with_3d(make_server(staff=()))
    out = _want(server, served, "grass")
    assert b"PNGDATA" in out and b"grass" in out
    assert b"JPGDATA" in _want(server, served, "rock")            # case-insensitive, other extension


def test_a_3d_server_serves_heights_info_from_the_world(served):
    server = with_3d(make_server(staff=()))
    out = _want(server, served, "heights.info")
    assert HEIGHTS_INFO in out


@pytest.mark.parametrize("name", ["start", "evil", "secret", "missing", "start.png", "../world/grass", ""])
def test_find_3d_asset_never_serves_levels_private_files_or_links_out(served, name):
    server = with_3d(make_server(staff=()))
    fs = FileSystem(server, str(served))
    assert fs.find_3d_asset(name) is None
    out = _want(server, served, name)
    assert not any(x in out for x in (b"GLEVNW01", b"OUTSIDE", b"NO\n", b"PNGDATA"))


def test_the_example_world_is_only_read_when_enable3d_is_on(monkeypatch):
    import pygserver.world3d as w3
    from pygserver.world3d.config3d import World3DError
    calls = []

    def fake_load(path):
        calls.append(path)
        raise World3DError("stop here")

    monkeypatch.setattr("pygserver.world3d.config3d.load_world3d", fake_load)
    server = SimpleNamespace(config=make_server(staff=()).config)
    assert w3.load_for_server(server) is None and calls == []
    server.config.enable3d = True
    server.config.base_dir = os.path.join(os.path.dirname(__file__), "..")
    w3.load_for_server(server)
    assert len(calls) == 1


def test_an_onlystaff_3d_server_advertises_the_plain_name():
    # onlystaff hides the server from the 3D clients' list: no "3 " prefix and HQ level 0.
    sent = _registration(with_3d(make_server(staff=(), onlystaff=True)))
    assert sent[2].startswith(b"\x36" + bytes([32 + len("pygserver")]) + b"pygserver")
    assert sent[2][len("pygserver") + 2:] == GOLDEN_REGISTRATION[2][len("pygserver") + 2:]
    assert sent[3] == b"8" + bytes([32])
