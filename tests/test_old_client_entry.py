"""The original-client (type 0, 1.411 and below) level entry and the login
greeting packets, against the reference server.

Reference: GServer-v2 local-beta4-2026-11-27 (upstream beta4 4182ea83):
- player/PlayerLogin.cpp:28-43, :85-90 (who is an original client),
- player/PlayerClientOriginal.cpp (warp :31-53, enterLevel :55-125,
  sendStaticLevelData :128-181, sendDynamicLevelData :184-249),
- player/PlayerClient.cpp:521-529 (the stage-0 greeting packets),
  server/src/Server.cpp:877-882 (the server message file).
"""

import pytest

from pygserver.handlers.versions import CLVER_1_411, CLVER_UNKNOWN, is_original_client, version_id
from pygserver.level import Level
from pygserver.protocol.builders import build_level_chest
from pygserver.protocol.constants import PLI, PLO, PLPERM, PLPROP, PLTYPE  # noqa: F401
from pygserver.protocol.packets import PacketBuilder, PacketReader
from pygserver.server_message import (
    MAX_MESSAGE_BYTES, read_server_message, rpg_window_text)

from .test_gmap_npc_range import gmap_world, new_npc, npc_props
from .test_gs1_wholemap import cell
from .test_level_entry_cache import (
    MOD_TIME, ids, make_player, make_server, run, sent, write_level)


def original(player, token="GNW13110"):
    """Mark `player` as the type-0 login of that token's build."""
    player.connection_type = PLTYPE.CLIENT
    player.client_version_id = version_id(token)
    player.client_version = 1.411
    return player


def decorated_level(tmp_path, name):
    level = Level.load(str(write_level(tmp_path, name)))
    level._links = [dict(dest_level="b.nw", x=0, y=0, width=2, height=1,
                         dest_x="playerx", dest_y="playery")]
    level._signs = {(3, 4): "hello"}
    return level


def old_world(tmp_path):
    server = make_server(tmp_path)
    for name in ("a.nw", "b.nw"):           # both files first: a link to a missing level is dropped
        write_level(tmp_path, name)
    for name in ("a.nw", "b.nw"):
        server.world.add_level(decorated_level(tmp_path, name))
    # One chest per level, the packet the item manager builds.
    server.item_manager.chest_packets = lambda player, level: build_level_chest(
        False, 5, 6, 1, 0)
    return server


# Static block of a first board: board (no layers or heights), the name only
# for the first level of the connection, links, signs, mod time, chests
# (Original.cpp:147-179), then ISLEADER (:221-222).
FIRST = [PLO.PLAYERWARP, PLO.BOARDPACKET, PLO.LEVELNAME, PLO.LEVELLINK,
         PLO.LEVELSIGN, PLO.LEVELMODTIME, PLO.LEVELCHEST, PLO.ISLEADER]
LATER = [PLO.PLAYERWARP, PLO.BOARDPACKET, PLO.LEVELLINK, PLO.LEVELSIGN,
         PLO.LEVELMODTIME, PLO.LEVELCHEST, PLO.ISLEADER]


def test_only_a_type_0_login_at_1_411_or_below_is_an_original_client():
    class P:
        pass
    for connection_type, token, expected in [
            (PLTYPE.CLIENT, "GNW13110", True),      # 1.411
            (PLTYPE.CLIENT, "GSERV018", True),      # 1.32
            (PLTYPE.CLIENT, "GNW24011", False),     # 2.0 is past CLVER_1_411
            (PLTYPE.CLIENT, "ZZZZZZZZ", True),      # UNKNOWN <= 1.411 (PlayerLogin.cpp:42)
            (PLTYPE.CLIENT2, "GNW13110", False),    # only PLTYPE_CLIENT (:88)
            (PLTYPE.CLIENT3, "GNW13110", False)]:
        player = P()
        player.connection_type = connection_type
        player.client_version_id = version_id(token)
        assert is_original_client(player) is expected
    assert CLVER_UNKNOWN <= CLVER_1_411
    assert not is_original_client(P())


def test_first_entry_at_login_is_the_original_sequence(tmp_path):
    """Login warp (level_loaded False): PLAYERWARP, the board alone, the
    level name, links, signs, mod time, chests, ISLEADER. No blank board
    first, no layers, no ghost icon, no Z prop, no second dynamic pass
    (Original.cpp:55-125, :128-181, :184-249)."""
    server = old_world(tmp_path)
    player = original(make_player(server))
    run(player.warp("a.nw", 30, 30))
    assert ids(player) == FIRST
    # PLAYERWARP {x*2}{y*2}{level} (PlayerClient.cpp:1305-1309 same form).
    body = dict(sent(player))[PLO.PLAYERWARP]
    assert body == bytes([32 + 60, 32 + 60]) + b"a.nw"
    assert PLO.LEVELBOARD not in ids(player) and PLO.GHOSTICON not in ids(player)


def test_a_warp_to_a_new_level_omits_the_level_name(tmp_path):
    """m_firstLevel: the name goes out for the first board only (:159-161)."""
    server = old_world(tmp_path)
    player = original(make_player(server))
    run(player.warp("a.nw", 30, 30))
    player.send_raw.reset_mock()
    run(player.warp("b.nw", 10, 12))
    assert ids(player) == LATER


def test_re_entry_of_a_visited_level_is_an_empty_board_only(tmp_path):
    """A level already left this session: PLO_LEVELBOARD with nothing, then
    the dynamic data; no chests, no mod time, no links or signs
    (:139-145 returns before :178)."""
    server = old_world(tmp_path)
    player = original(make_player(server))
    run(player.warp("a.nw", 30, 30))
    run(player.warp("b.nw", 30, 30))
    player.send_raw.reset_mock()
    run(player.warp("a.nw", 30, 30))
    assert ids(player) == [PLO.PLAYERWARP, PLO.LEVELBOARD, PLO.ISLEADER]


def test_a_same_level_warp_only_moves_the_player(tmp_path):
    """Original::warp on the level it is on sends X2/Y2 (:41-44)."""
    server = old_world(tmp_path)
    player = original(make_player(server))
    run(player.warp("a.nw", 30, 30))
    player.send_raw.reset_mock()
    run(player.warp("a.nw", 40, 41))
    assert ids(player) == [PLO.PLAYERPROPS]


@pytest.mark.parametrize("client_time,expected", [
    (MOD_TIME, [PLO.LEVELBOARD, PLO.LEVELCHEST, PLO.ISLEADER]),
    (MOD_TIME + 100, [PLO.BOARDPACKET, PLO.LEVELLINK, PLO.LEVELSIGN,
                      PLO.LEVELMODTIME, PLO.LEVELCHEST, PLO.ISLEADER]),
])
def test_a_client_cache_time_equal_to_the_levels_skips_the_board(
        tmp_path, client_time, expected):
    """`clientCachedTime != levelModTime` decides (:153), so a NEWER client
    time still gets the board, unlike the modern `<` rule; an equal one gets
    the empty board and the chests but no mod time (:167-179). A client
    warp (PLI_LEVELWARPMOD) enters without PLAYERWARP."""
    server = old_world(tmp_path)
    player = original(make_player(server))
    run(player.warp("a.nw", 30, 30))
    player.send_raw.reset_mock()
    packet = (PacketBuilder().write_gint5(client_time).write_gchar(60)
              .write_gchar(60).write_bytes(b"b.nw").build())
    run(player._dispatch_packet(PLI.LEVELWARPMOD, packet))
    got = ids(player)
    # Board of b.nw: the name was already sent for a.nw.
    assert got == expected


def gmap_original(tmp_path):
    """The 3x3 world m.gmap for a 1.411 login, with an NPC on the centre
    cell (1,1) and one in the far corner (2,2)."""
    server = gmap_world(tmp_path)
    server.item_manager.chest_packets = lambda player, level: b""
    near = new_npc(server, cell(1, 1))
    far = new_npc(server, cell(2, 2))
    return server, original(make_player(server)), near, far


def test_a_gmap_entry_names_the_map_and_serves_the_stored_map_position(tmp_path):
    """Original::warp (PlayerClientOriginal.cpp:39-53) sends PLAYERWARP, never
    PLAYERWARP2, with the GMAP's name (`level->levelName`) and a position
    local to the STORED map position, which it never updates (against
    PlayerClient.cpp:1291-1296): (0,0) for an original client. Entering cell
    (1,1) at (30,30) is therefore tile (94,94) of the gmap level. The board
    and the level name are those of the sub-level at (0,0) (:63-86, :128-181),
    and the NPCs are the 3x3 around the GLOBAL position, cell (1,1) here
    (Level.cpp:3425-3477), under the gmap's name (Level.cpp:1469-1472)."""
    server, player, near, far = gmap_original(tmp_path)
    run(player.warp(cell(1, 1), 30, 30))
    got = sent(player)
    first = [i for i, _ in got]
    assert first[0] == PLO.PLAYERWARP and PLO.PLAYERWARP2 not in first
    assert PLO.GHOSTICON not in first and PLO.BOARDLAYER not in first
    bodies = dict(got)
    assert bodies[PLO.PLAYERWARP] == bytes([32 + 188, 32 + 188]) + b"m.gmap"
    assert bodies[PLO.LEVELNAME] == cell(0, 0).encode()
    assert [b for i, b in got if i == PLO.SETACTIVELEVEL] == [b"m.gmap"]
    assert sorted(npc_props(player)) == sorted([near.id, far.id])
    assert (player.x, player.y) == (94, 94)
    assert player.level is server.world.get_level(cell(0, 0))


def test_a_warp_between_segments_of_the_gmap_only_moves_the_player(tmp_path):
    """account.level is already the gmap, so Original::warp sets X2/Y2 and
    nothing else (:41-44), the position again local to map position (0,0)."""
    server, player, near, far = gmap_original(tmp_path)
    run(player.warp(cell(1, 1), 30, 30))
    player.send_raw.reset_mock()
    run(player.warp(cell(2, 0), 10, 12))
    assert ids(player) == [PLO.PLAYERPROPS]
    # The packet carries X2 and Y2 (pixels, sign-folded): 138 and 12 tiles.
    expected = (PacketBuilder().write_gchar(PLPROP.X2).write_gshort(138 * 16 * 2)
                .write_gchar(PLPROP.Y2).write_gshort(12 * 16 * 2).build())
    assert dict(sent(player))[PLO.PLAYERPROPS] == expected
    assert (player.x, player.y) == (138, 12)
    assert player.level is server.world.get_level(cell(0, 0))


def test_re_entering_the_gmap_after_a_plain_level_is_an_empty_board(tmp_path):
    """The sub-level at (0,0) was left earlier in the session, so only the
    empty board goes out (:139-145), after a warp that names the gmap again,
    then the active level for the NPCs of the 3x3 around the new global
    position."""
    server, player, near, far = gmap_original(tmp_path)
    run(player.warp(cell(1, 1), 30, 30))
    run(player.warp("a.nw", 30, 30))
    player.send_raw.reset_mock()
    run(player.warp(cell(2, 2), 5, 6))
    got = sent(player)
    assert [i for i, _ in got][:2] == [PLO.PLAYERWARP, PLO.LEVELBOARD]
    assert dict(got)[PLO.PLAYERWARP].endswith(b"m.gmap")
    assert PLO.LEVELNAME not in dict(got) and PLO.BOARDPACKET not in dict(got)
    # Cell (2,2) at (5,6) is global (133,134): the 3x3 around it holds the
    # (1,1) and (2,2) NPCs, so the active level is named; their props are
    # unchanged since the cell was last seen and so are not sent again
    # (Level.cpp:1456-1479, getAllPropsPacket(time)).
    assert [b for i, b in got if i == PLO.SETACTIVELEVEL] == [b"m.gmap"]
    assert npc_props(player) == {}


def test_a_client_warp_naming_a_segment_sends_that_segments_board_first(tmp_path):
    """PLI_LEVELWARP naming a segment of a gmap (PlayerClientPackets.cpp:
    79-87): the named segment's static data, then the warp, whose entry
    serves the segment at the stored map position."""
    server, player, near, far = gmap_original(tmp_path)
    run(player.warp("a.nw", 30, 30))
    player.send_raw.reset_mock()
    packet = (PacketBuilder().write_gchar(60).write_gchar(60)
              .write_bytes(cell(1, 1).encode()).build())
    run(player._dispatch_packet(PLI.LEVELWARP, packet))
    got = ids(player)
    assert got.index(PLO.BOARDPACKET) < got.index(PLO.PLAYERWARP)
    assert dict(sent(player))[PLO.PLAYERWARP].endswith(b"m.gmap")


def test_a_client_warp_naming_the_gmap_warps_with_the_position_as_given(tmp_path):
    """PlayerClientPackets.cpp:70-73 forces `warp(gmapName, position)` and
    PlayerClientOriginal::warp (:31-53) keeps the position, never looking up
    a segment: (250, 10) lies outside the 3x3 map and still warps, to the
    sub-level at map position (0,0) (:63-86)."""
    server, player, near, far = gmap_original(tmp_path)
    run(player.warp("a.nw", 30, 30))
    player.send_raw.reset_mock()
    run(player.client_warp("m.gmap", 250, 10, None))
    got = dict(sent(player))
    assert PLO.WARPFAILED not in got
    assert got[PLO.PLAYERWARP].endswith(b"m.gmap")
    assert (player.x, player.y) == (250, 10)
    assert player.level is server.world.get_level(cell(0, 0))


def test_a_modern_client_keeps_its_entry_sequence(tmp_path):
    """The same world for a type-5 login: blank board, ghost icon, doubled
    dynamic data (PlayerClient.cpp:1481-1661), as before."""
    server = old_world(tmp_path)
    player = make_player(server)
    player.connection_type = PLTYPE.CLIENT3
    player.client_version_id = version_id("G3D0311C")
    run(player.warp("a.nw", 30, 30))
    got = ids(player)
    assert got[:4] == [PLO.PLAYERWARP, PLO.LEVELNAME, PLO.LEVELBOARD, PLO.BOARDPACKET]
    assert got.count(PLO.GHOSTICON) == 2


# -- the greeting packets ---------------------------------------------------------------

def test_rpg_window_text_matches_the_reference_shape():
    """PlayerClient.cpp:523: `"Welcome to <name>.","<vendor> <name>
    programmed by <credits>."`; a line break in the name cannot split it."""
    text = rpg_window_text("My\nServer")
    assert text.startswith('"Welcome to MyServer.","')
    assert text.endswith('."') and "\n" not in text


def test_the_server_message_is_one_line_inside_the_server_folder(tmp_path):
    """Server::loadServerMessage: CR removed, LF to a space (Server.cpp:
    879-881). An absent file is an empty message."""
    assert read_server_message(tmp_path) == ""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "servermessage.html").write_bytes(b"<b>hi</b>\r\nsecond\nthird")
    assert read_server_message(tmp_path) == "<b>hi</b> second third"


def test_the_server_message_is_capped(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "servermessage.html").write_bytes(b"x" * (MAX_MESSAGE_BYTES * 3))
    assert len(read_server_message(tmp_path)) == MAX_MESSAGE_BYTES


def test_a_symlink_out_of_the_server_folder_is_not_read(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET")
    folder = tmp_path / "srv"
    (folder / "config").mkdir(parents=True)
    (folder / "config" / "servermessage.html").symlink_to(outside)
    assert read_server_message(folder) == ""


def test_a_symlink_inside_the_server_folder_is_not_read_either(tmp_path):
    """A link to another file of the folder (an account file) would send that
    file's text to every client at login."""
    (tmp_path / "accounts").mkdir()
    (tmp_path / "accounts" / "admin.txt").write_text("SECRET")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "servermessage.html").symlink_to("../accounts/admin.txt")
    assert read_server_message(tmp_path) == ""


def test_a_symlinked_config_directory_is_not_read(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "servermessage.html").write_text("SECRET")
    (tmp_path / "config").symlink_to("real")
    assert read_server_message(tmp_path) == ""


def test_a_folder_that_is_a_directory_named_like_the_file_is_not_read(tmp_path):
    (tmp_path / "config" / "servermessage.html").mkdir(parents=True)
    assert read_server_message(tmp_path) == ""


@pytest.mark.parametrize("type_byte, token, rpg", [
    (0, "GNW13110", False),    # 1.411: start message and server text only
    (0, "GNW03081", False),    # 2.05
    (0, "ZZZZZZZZ", False),    # CLVER_UNKNOWN sits below the 2.1 gate
    (0, "GNW31101", True),     # 2.1
    (4, "GNW01113", True),     # 2.21
    (5, "G3D0311C", True),     # 6.037
])
async def test_the_greeting_goes_to_each_version_class(tmp_path, type_byte, token, rpg):
    """PlayerClient.cpp:522-529: the RPG window from 2.1 (:522), the start
    message (:526) and the bare server text (:529) to every client, between
    the reset and the staff guilds; the message text is the folder's
    config/servermessage.html, one line."""
    from .test_classic_login import KEY, login_frame, login_player
    from .test_classic_login import make_server as classic_server
    server, manager = classic_server(tmp_path)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "servermessage.html").write_bytes(b"line one\r\nline two")
    key = None if (type_byte == 0 and token == "GSERV018") else KEY
    player = login_player(server, [login_frame(type_byte, token, key)])
    try:
        assert await player._handle_login() is True
    finally:
        manager._save_executor.shutdown(wait=True)
    lead = player.session.send_login_response.await_args.args[0]
    packets = [p for p in lead.split(b"\n") if p]
    got = [p[0] - 32 for p in packets]
    expected = [PLO.RESETCLIENT] + ([PLO.RPGWINDOW] if rpg else []) + [
        PLO.STARTMESSAGE, PLO.SERVERTEXT, PLO.STAFFGUILDS]
    start = got.index(PLO.RESETCLIENT)
    assert got[start:start + len(expected)] == expected
    by_id = {p[0] - 32: p[1:] for p in packets}
    assert by_id[PLO.STARTMESSAGE] == b"line one" + b"line two".rjust(9)
    assert by_id[PLO.SERVERTEXT] == b""
    if rpg:
        assert by_id[PLO.RPGWINDOW].startswith(b'"Welcome to ')
