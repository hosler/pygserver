"""pygserver against the reference delta bc54973f..4182ea83 (GServer-v2
origin/beta4, 2026-11-25) and the review items that came with it.

Each test names the reference line it pins; the delta notes live in the
workspace scratchpad (gserver-sync-1127/spec-delta.md).
"""

import asyncio
import math
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from pygserver.config import ServerConfig
from pygserver.handlers.combat import CombatHandlers
from pygserver.handlers.items import ItemHandlers
from pygserver.level import Level
from pygserver.protocol.constants import PLI, PLO, PLPROP
from pygserver.protocol.packets import (
    PacketBuilder, PacketReader, build_hurt_player, build_player_props)
from tests.test_gs1_hit_events import FakePlayer, make_server_and_level
from tests.test_level_entry_cache import (
    FakeClock, MOD_TIME, gmap_world, ids, loaded_player, run, sent, two_levels,
    warp_mod, warp_plain)


@pytest.fixture
def clock(monkeypatch):
    from pygserver import level_cache
    fake = FakeClock()
    monkeypatch.setattr(level_cache, "clock", fake)
    return fake


def options_file(tmp_path, text):
    path = tmp_path / "serveroptions.txt"
    path.write_text(text, encoding="latin-1")
    return ServerConfig.from_file(str(path))


# -- server options -----------------------------------------------------------

def test_unstick_options_default_like_the_reference(tmp_path):
    """Server.h:120-122."""
    config = options_file(tmp_path, "name = x\n")
    assert (config.unstickmelevel, config.unstickmex, config.unstickmey,
            config.unstickmetime) == ("onlinestartlocal.nw", 30.0, 30.5, 30)


def test_unstick_options_are_read_as_the_reference_types(tmp_path):
    """SettingCache<std::string>, <float> (string::toFloat: from_chars over the
    whole value, else 0) and <int> (StringUtils.h:1319-1376)."""
    config = options_file(tmp_path, "unstickmelevel = safe.nw\nunstickmex = 12.1\n"
                                    "unstickmey = +3\nunstickmetime = 12s\n")
    assert config.unstickmelevel == "safe.nw"
    assert config.unstickmex == struct.unpack("<f", struct.pack("<f", 12.1))[0]
    assert config.unstickmey == 0.0              # from_chars takes no '+'
    assert config.unstickmetime == 0


def test_guest_account_options(tmp_path):
    """Server.h:180-181."""
    assert (ServerConfig().saveguestaccounts, ServerConfig().allowguestaccountconversion) == (False, True)
    config = options_file(tmp_path, "saveguestaccounts = true\nallowguestaccountconversion = no\n")
    assert (config.saveguestaccounts, config.allowguestaccountconversion) == (True, True)


def test_the_deletelevel_safe_place_comes_from_the_options(tmp_path):
    from pygserver.world import World
    server = two_levels(tmp_path)
    server.config.unstickmelevel = "b.nw"
    server.config.unstickmex, server.config.unstickmey = 5.0, 6.0
    player = loaded_player(server)
    run(player.warp("a.nw", 30, 30))
    assert run(server.world.warp_to_safe_place(player, avoid="a.nw")) is True
    assert (player.level.name, player.x, player.y) == ("b.nw", 5.0, 6.0)


# -- listserver versions ------------------------------------------------------

def test_listserver_versions_are_all_in_the_reference_table():
    """gs2lib IUtil.cpp:59-132 has no GNW01940."""
    import inspect
    from pygserver import listserver
    from pygserver.handlers.versions import CLIENT_VERSION_TOKENS as VERSIONS
    source = inspect.getsource(listserver)
    line = next(l for l in source.splitlines() if l.strip().startswith('versions = "'))
    listed = line.split('"')[1].split(",")
    assert "GNW01940" not in listed
    assert all(code in VERSIONS for code in listed)


# -- unsigned id reads ----------------------------------------------------------

def test_nc_npc_ids_are_read_unsigned():
    """PlayerNCPackets.cpp:51: readGUInt. A first byte below 0x20 is a negative
    readGInt but a wrapped unsigned id."""
    from pygserver.nc import NCManager
    manager = NCManager.__new__(NCManager)
    seen = []
    manager.server = SimpleNamespace(npc_manager=SimpleNamespace(
        get_npc=lambda npc_id: seen.append(npc_id)))
    run(manager._handle_npc_get(SimpleNamespace(), bytes([0x1F, 0x20, 0x21])))
    assert seen == [(-16384 + 1) & 0xFFFFFFFF]


def test_the_raw_data_size_is_read_unsigned():
    """IPacketHandler.h:369-373: m_rawPacketSize = readGUInt()."""
    from pygserver.player import Player
    player = Player.__new__(Player)
    player._raw_packet_size = None
    player._raw_packet_data = bytearray()
    player._dispatch_packet = AsyncMock()
    player.session = SimpleNamespace(decrypt_packet=lambda packet: packet)
    body = bytes([PLI.RAWDATA + 32, 0x1F, 0x20, 0x20]) + b"\n"
    run(Player._handle_packets(player, body))
    assert player._raw_packet_size == (-16384) & 0xFFFFFFFF


# -- knockback ------------------------------------------------------------------

@pytest.mark.parametrize("source,expected", [
    ((20.0 + 1.5, 10.0 + 2.0), (64, 64)),          # no direction: 64, 64
    ((24.0 + 1.5, 10.0 + 2.0), (0, 64)),           # pushed 4 tiles left
    ((16.0 + 1.5, 10.0 + 2.0), (128, 64)),         # pushed 4 tiles right
    ((20.0 + 1.5, 14.0 + 2.0), (64, 0)),           # pushed up
])
def test_server_knockback_is_centred_on_64(source, expected):
    """Server::hitPlayer (Server.cpp:1986-2011): int16(d * 16) + 64 as uint8,
    the d vector pushed 4 tiles; the client reads byte - 0x60 (decompiled
    client TClient.cpp:5305-5306). On the wire 64 is byte 0x60."""
    from pygserver.combat import hit_player_push
    target = SimpleNamespace(x=20.0, y=10.0, level=None)
    assert hit_player_push(target, *source) == expected
    packet = build_hurt_player(0, *expected, 2)
    assert packet[3] - 0x60 == expected[0] - 64
    assert packet[4] - 0x60 == expected[1] - 64


def test_an_arrow_hit_no_longer_sends_0xff_for_a_push_left():
    from pygserver.combat import Arrow
    server, level = make_server_and_level()
    victim = FakePlayer(5)
    victim.level, victim.x, victim.y, victim.hearts = level, 10.0, 10.0, 3.0
    victim.client_status = 0
    level.add_player(victim)
    server._players[victim.id] = victim
    server.audience.players_on_level = lambda name, exclude=None: [victim]

    async def go():
        await server.combat_manager.apply_damage(victim, 1, 0, 64)
    run(go())
    hurt = victim.sent[0]
    assert hurt[0] == PLO.HURTPLAYER + 32 and hurt[3] == 0x20 and hurt[4] == 0x60


# -- client level warps -----------------------------------------------------------

def test_a_client_warp_is_refused_with_the_npc_server_and_no_clientside_links(tmp_path, clock):
    """f98c1d55 (PlayerClientPackets.cpp:63-67): PLO_WARPFAILED names the
    level; the fallback warp to the player's own level changes nothing."""
    server = two_levels(tmp_path, serverside=True, clientsidelinks=False)
    player = loaded_player(server)
    run(player.warp("b.nw", 30, 30))
    player.send_raw.reset_mock()
    run(player._dispatch_packet(PLI.LEVELWARP, warp_plain(10, 12, "a.nw")))
    assert sent(player) == [(PLO.WARPFAILED, b"a.nw")]
    assert (player.level.name, player.x, player.y) == ("b.nw", 30, 30)


def test_a_client_warp_is_allowed_with_clientside_links_or_no_npc_server(tmp_path, clock):
    for options in ({"serverside": True, "clientsidelinks": True},
                    {"serverside": False, "clientsidelinks": False}):
        server = two_levels(tmp_path, **options)
        player = loaded_player(server)
        run(player.warp("b.nw", 30, 30))
        run(player._dispatch_packet(PLI.LEVELWARP, warp_plain(10, 12, "a.nw")))
        assert player.level.name == "a.nw"


def test_a_client_warp_to_an_unknown_level_sends_nothing(tmp_path, clock):
    """getLoadedLevel fails, no PLO_WARPFAILED on that path, and the fallback
    warp to the player's own level is a no-op (PlayerClientPackets.cpp:89-101)."""
    server = two_levels(tmp_path)
    player = loaded_player(server)
    run(player.warp("b.nw", 30, 30))
    player.send_raw.reset_mock()
    run(player._dispatch_packet(PLI.LEVELWARP, warp_plain(10, 12, "nosuch.nw")))
    assert sent(player) == [] and player.level.name == "b.nw"


# -- PLI_ENTERLEVEL and the sparring zone ------------------------------------------

def test_enter_level_on_a_sparring_segment_drops_100_ap_to_99(tmp_path, clock):
    """enterSubLevel (PlayerClient.cpp:1379-1385)."""
    server = two_levels(tmp_path)
    player = loaded_player(server)
    run(player.warp("a.nw", 30, 30))
    server.world.get_level("a.nw").is_sparring_zone = True
    player.ap, player.ap_counter = 100, 0
    player.send_raw.reset_mock()
    run(player._dispatch_packet(PLI.ENTERLEVEL, b"!"))
    assert (player.ap, player.ap_counter) == (99, 1)
    assert (PLO.PLAYERPROPS, build_player_props({PLPROP.ALIGNMENT: 99})[1:-1]) in sent(player)


def test_a_sparring_npc_goes_only_to_players_on_its_segment(tmp_path, clock):
    """Level.cpp:1474-1477: after the first NPC of a level run, a
    sparring-zone NPC on another segment is skipped."""
    from tests.test_gmap_npc_range import gmap_world as grid_world, new_npc, npc_props
    server = grid_world(tmp_path)
    plain = new_npc(server, "c00.nw")        # the first NPC of the run
    spar = new_npc(server, "c10.nw")
    spar.client_script = "sparringzone"
    player = loaded_player(server)
    run(player.warp("c11.nw", 30, 30))
    assert plain.id in npc_props(player) and spar.id not in npc_props(player)


# -- GRALATS2 ----------------------------------------------------------------------

def test_a_gralat_pickup_sends_both_counts_capped_at_999999999():
    """PlayerClient::addItem (PlayerClient.cpp:2274-2280), PlayerProps.cpp:1118-1129."""
    from pygserver.items import ItemManager
    from pygserver.protocol.constants import LevelItemType
    server = SimpleNamespace()
    manager = ItemManager.__new__(ItemManager)
    manager.server = server
    player = SimpleNamespace(rupees=999_999_990, send_props=AsyncMock(),
                             has_weapon=lambda name: True, id=1)
    run(manager.give_item_to_player(player, LevelItemType.GOLDRUPEE))
    assert player.rupees == 999_999_999
    player.send_props.assert_awaited_once_with({PLPROP.RUPEESCOUNT: 999_999_999, 83: 999_999_999})
    packet = build_player_props({PLPROP.RUPEESCOUNT: 999_999_999, 83: 999_999_999})
    reader = PacketReader(packet[1:])
    assert reader.read_gchar() == 3
    reader.read_gint3()
    assert reader.read_gchar() == 83 and reader.read_gint5() == 999_999_999


@pytest.mark.parametrize("serverside,expected_rupees,expected_back", [
    (True, 5, {PLPROP.RUPEESCOUNT: 5, 83: 5}),
    (False, 999_999_999, None),
])
def test_client_gralat_props_follow_the_restricted_rule(tmp_path, clock, serverside,
                                                       expected_rupees, expected_back):
    """GRALATS (3) / GRALATS2 (83) from the client: refused and sent back with
    the NPC server, else stored with the clamp (PlayerProps.cpp:247-258,
    1118-1129)."""
    server = two_levels(tmp_path, serverside=serverside)
    player = loaded_player(server)
    run(player.warp("a.nw", 30, 30))
    player.rupees = 5
    player.send_props = AsyncMock()
    body = build_player_props({PLPROP.RUPEESCOUNT: 7, 83: 2_000_000_000})[1:-1]
    run(player._dispatch_packet(PLI.PLAYERPROPS, body))
    assert player.rupees == expected_rupees
    if expected_back is None:
        assert all(83 not in call.args[0] for call in player.send_props.await_args_list)
    else:
        player.send_props.assert_any_await(expected_back)


def test_a_loaded_gralat_count_is_clamped():
    """FlatFileAccountLoader.cpp:262-270."""
    from pygserver.account import Account
    assert Account.from_dict({"account_name": "a", "rupees": 5_000_000_000}).rupees == 999_999_999
    assert Account.from_dict({"account_name": "a", "rupees": -3}).rupees == 0


# -- NPC clientside script delivery -------------------------------------------------

def make_npc_world(**options):
    from pygserver.server import GameServer
    from pygserver.npc import NPC
    server = GameServer(ServerConfig(**options))
    level = Level("s.nw")
    server.world.add_level(level)
    npc = NPC(5)
    level.add_npc(npc)
    server.npc_manager._npcs[npc.id] = npc
    return server, npc


@pytest.mark.parametrize("engine,expected", [("", "if (created) {}"), ("gs1", "if (created) {}"),
                                             ("gs2", "")])
def test_modern_withholds_raw_client_text_unless_the_client_engine_is_gs1(engine, expected):
    """Script.cpp:630-641 (4c28ff29): with no bytecode on a modern server the
    clientside text goes in NPCPROP_SCRIPT only when the default client engine
    (NPCServer.cpp:60-61, GS1 when unset) is GS1."""
    from pygserver.protocol.constants import NPCPROP
    server, npc = make_npc_world(default_scriptengine_client=engine)
    server.npc_manager.attach_gs1(npc, "//#CLIENTSIDE\nif (created) {}", fire_created=False)
    npc.client_bytecode = b""
    npc._bytecode_gate = lambda: True      # modern, NPC server, compiler present
    assert npc.wire_props()[NPCPROP.SCRIPT] == expected


def test_a_sparring_zone_is_sent_raw_and_never_compiled():
    """Script.cpp:621-623, NPC.cpp:779-781 (3acbeda7)."""
    from pygserver.protocol.constants import NPCPROP
    server, npc = make_npc_world(default_scriptengine_client="gs2")
    server.npc_manager.attach_gs1(npc, "//#CLIENTSIDE\nsparringzone", fire_created=False)
    npc._bytecode_gate = lambda: True
    assert npc.client_bytecode == b"" and npc.is_sparring_zone
    assert npc.wire_props()[NPCPROP.SCRIPT] == "sparringzone"
    assert npc.level.is_sparring_zone


def test_newmain_sends_the_raw_text_whatever_the_engine():
    from pygserver.protocol.constants import NPCPROP
    server, npc = make_npc_world(default_scriptengine_client="gs2", generation="newmain")
    server.npc_manager.attach_gs1(npc, "//#CLIENTSIDE\nmessage hi;\nsay 1;", fire_created=False)
    assert npc.wire_props()[NPCPROP.SCRIPT] == "message hi;\xa7say 1;"


# -- continuous ganis -------------------------------------------------------------

def test_setting_the_same_continuous_gani_is_ignored():
    """NPC.cpp:1287-1300 (7d177cb6)."""
    from pygserver.gs1.commands.character import _c_setani
    from pygserver.gs2 import GS2Gani
    marks = []
    npc = SimpleNamespace(gani="spin", mark_dirty=lambda: marks.append(1))
    ganis = {"spin": GS2Gani(name="spin", continuous=True),
             "walk2": GS2Gani(name="walk2", continuous=False)}
    gs2 = SimpleNamespace(find_loaded_gani=lambda name: ganis.get(name.lower()))
    host = SimpleNamespace(server=SimpleNamespace(gs2_manager=gs2),
                           _dirty=lambda target: target.mark_dirty())
    _c_setani(host, ["spin"], npc, None, None)
    assert marks == []
    npc.gani = "walk2"
    _c_setani(host, ["walk2"], npc, None, None)
    assert marks == [1]
    _c_setani(host, ["spin"], npc, None, None)
    assert npc.gani == "spin" and marks == [1, 1]


# -- NPC move bit 32 -----------------------------------------------------------

def test_move_dir_blockcheck_tests_the_sides_the_move_goes_towards():
    """NPC.cpp:446-495 (bc54973f): bit 32 tests top for dy < 0, left for
    dx < 0, bottom for dy > 0, right for dx > 0; bit 4 the facing side."""
    from pygserver import npc_motion
    npc = SimpleNamespace(direction=2, shape=(32, 32), image="block.png",
                          gani="", head_image="", body_image="")
    move = npc_motion.NPCMove(origin=(0, 0), destination=(-16, -16), duration_ms=100,
                              options=npc_motion.MOVE_DIR_BLOCKCHECK)
    import pygserver.collision as collision
    original = collision.npc_is_character
    collision.npc_is_character = lambda n: False
    try:
        assert npc_motion._probe_points(npc, move, (0, 0)) == [(16, 0), (0, 16)]
        move.options |= npc_motion.BLOCKCHECK
        assert npc_motion._probe_points(npc, move, (0, 0)) == [(16, 0), (0, 16), (16, 32)]
    finally:
        collision.npc_is_character = original
    assert npc_motion.OPTION_MASK == 0x3F


# -- small handlers -----------------------------------------------------------

def test_a_short_baddy_add_is_ignored(tmp_path, clock):
    """PlayerClientPackets.cpp:554: fewer than four bytes."""
    server = two_levels(tmp_path)
    player = loaded_player(server)
    run(player.warp("a.nw", 30, 30))
    server.baddy_manager.add_baddy = AsyncMock()
    run(player._dispatch_packet(PLI.BADDYADD, bytes([40, 40, 33])))
    server.baddy_manager.add_baddy.assert_not_awaited()


def test_process_running_is_handled_silently(tmp_path, clock):
    server = two_levels(tmp_path)
    player = loaded_player(server)
    player.send_raw.reset_mock()
    run(player._dispatch_packet(PLI.PROCESSRUNNING, b"!"))
    assert player.send_raw.await_count == 0
    assert PLI.PROCESSRUNNING not in player._unhandled_packet_ids


def test_server_options_get_without_the_file_is_a_bare_reply(tmp_path):
    """PlayerRCPackets.cpp:51-55."""
    from pygserver.rc import RCManager, RCSession
    config = ServerConfig()
    config.options_path = str(tmp_path / "missing" / "serveroptions.txt")
    server = SimpleNamespace(config=config)
    manager = RCManager(server)
    player = SimpleNamespace(id=1, account_name="admin", send_raw=AsyncMock())
    run(manager._handle_server_options_get(RCSession(player=player, rights=0), b""))
    player.send_raw.assert_awaited_once_with(bytes([PLO.RC_SERVEROPTIONSGET + 32]) + b"\n")


# -- RC upload ------------------------------------------------------------------

def upload(name, data):
    return PacketBuilder().write_gstring(name).write_bytes(data).build()


def test_an_empty_upload_is_answered_before_any_rights_check(tmp_path):
    """PlayerRCPackets.cpp:1314-1320 (6e8f1498): "No data received for
    <folder/file>", even for a protected file the RC may not write."""
    from tests.test_rc_reference_packets import _upload_manager
    server, manager, player, session = _upload_manager(tmp_path)
    session.file_browser_path = "config"
    run(manager._handle_file_browser_up(session, upload("serveroptions.txt", b"")))
    assert b"No data received for config/serveroptions.txt" in player.send_raw.await_args.args[0]
    assert not (tmp_path / "config" / "serveroptions.txt").exists()


def test_an_upload_loses_one_trailing_newline(tmp_path):
    """PlayerRCPackets.cpp:1353-1356."""
    from tests.test_rc_reference_packets import _upload_manager
    server, manager, player, session = _upload_manager(tmp_path)
    (tmp_path / "levels").mkdir(exist_ok=True)
    run(manager._handle_file_browser_up(session, upload("a.txt", b"one\ntwo\n\n")))
    assert (tmp_path / "levels" / "a.txt").read_bytes() == b"one\ntwo\n"


def test_a_protected_upload_without_the_right_is_refused(tmp_path):
    """PlayerRCPackets.cpp:1322-1349: an important file needs
    MODIFYSTAFFACCOUNT or the file's own right."""
    from tests.test_rc_reference_packets import _upload_manager
    server, manager, player, session = _upload_manager(tmp_path)
    server.account_manager.get_account.return_value = SimpleNamespace(
        folders=["rw config/*"])
    session.file_browser_path = "config"
    (tmp_path / "config").mkdir(exist_ok=True)
    run(manager._handle_file_browser_up(session, upload("serveroptions.txt", b"x=1\n")))
    assert b"Insufficent rights to upload config/serveroptions.txt" in player.send_raw.await_args.args[0]
    assert not (tmp_path / "config" / "serveroptions.txt").exists()


# -- verbatim relays ---------------------------------------------------------------

LOW_HIGH = bytes([0x1E, 0xE5])          # below 0x20 and above 0xDF


def relay_of(server):
    return server.broadcasts[-1][1]


def handler_player(server, level, pid=300):
    player = FakePlayer(pid)
    player.server, player.level = server, level
    player.bombs = player.arrows = 5
    player.send_props = AsyncMock()
    player.layer = 0
    return player


@pytest.mark.parametrize("handler,packet_id,with_id,payload", [
    (CombatHandlers._handle_bomb_add, PLO.BOMBADD, True, LOW_HIGH + bytes([0x21, 0x40])),
    (CombatHandlers._handle_bomb_del, PLO.BOMBDEL, False, LOW_HIGH),
    (CombatHandlers._handle_arrow_add, PLO.ARROWADD, True, LOW_HIGH + bytes([0x22, 0x20, 0xF0])),
    (CombatHandlers._handle_fire_spy, PLO.FIRESPY, True, bytes([0x1F, 0xE9])),
    (ItemHandlers._handle_item_del, PLO.ITEMDEL, False, LOW_HIGH),
])
def test_client_packets_are_relayed_byte_for_byte(handler, packet_id, with_id, payload):
    """`<< (pPacket.text() + 1)`: PlayerClientPackets.cpp:244, 255, 308, 329, 396."""
    server, level = make_server_and_level()
    server.item_manager = MagicMock()
    player = handler_player(server, level)
    run(handler(player, payload))
    head = bytes([packet_id + 32]) + (bytes([300 // 128 + 32, 300 % 128 + 32]) if with_id else b"")
    assert relay_of(server) == head + payload + b"\n"


def test_a_relay_ends_at_a_zero_byte():
    from pygserver.protocol.packets import build_relay
    assert build_relay(PLO.BOMBDEL, b"AB\0CD") == bytes([PLO.BOMBDEL + 32]) + b"AB\n"


def test_the_bomb_position_is_taken_mod_128():
    """PlayerClientPackets.cpp:224: readGUChar() % 128."""
    server, level = make_server_and_level()
    player = handler_player(server, level)
    run(CombatHandlers._handle_bomb_add(player, bytes([0x1E, 0x40, 0x21, 0x40])))
    bomb, = server.combat_manager.get_bombs_on_level(level.name)
    assert bomb.x == ((0x1E - 32) % 256 % 128) / 2.0 and bomb.y == 16.0


def test_item_add_relays_the_original_item_id_through_writegchar():
    """PlayerClientPackets.cpp:376: rebuilt with `(char)` values; an unknown
    item id is relayed as sent, a position byte below 0x20 becomes 0xFF."""
    from pygserver.items import ItemManager
    server, level = make_server_and_level()
    server.config = ServerConfig()
    server.item_manager = ItemManager(server)
    player = handler_player(server, level)
    run(ItemHandlers._handle_item_add(player, bytes([0x1E, 0x40, 0x20 + 60])))
    assert relay_of(server) == bytes([PLO.ITEMADD + 32, 0xFF, 0x40, 0x20 + 60]) + b"\n"


# -- deletelevel ----------------------------------------------------------------

def test_deletelevel_does_nothing_unless_the_level_loads(tmp_path):
    """GS1Commands.cpp:1115: getLoadedLevelNoHint must return a level."""
    server = two_levels(tmp_path)
    bad = tmp_path / "broken.nw"
    bad.write_bytes(b"not a level")
    server.world.get_level = lambda name: None
    assert server.world.delete_level_file("broken.nw") is None
    assert bad.exists()


# -- GS1 tile tests ---------------------------------------------------------------

@pytest.mark.parametrize("value,tile", [(-0.5, 0), (-1.0, -1), (0.9999999999, 0), (2.7, 2)])
def test_gs1_tile_positions_use_doubleasintegralfloor(value, tile):
    """CommonTypes.h:384-390 (cdc2062a uses it in onwall/onwater/tiletype):
    truncation after an epsilon nudge away from zero."""
    from pygserver.gs1.host import _integral_floor
    assert _integral_floor(value) == tile


# -- review fixes: float options, typed player lookups -------------------------------

@pytest.mark.parametrize("text,expected", [
    ("nan(1)", "nan"), ("nan", "nan"), ("-inf", -math.inf), ("infinity", math.inf),
    ("1e999", 0.0), ("1e39", 0.0), ("-1e39", 0.0), ("2.5", 2.5),
])
def test_float_options_never_raise_and_match_from_chars(tmp_path, text, expected):
    """from_chars<float> reads nan(...)/inf as themselves and leaves an
    out-of-range value unset (read here as 0). A bad line must not stop the
    config load."""
    from pygserver.config import _float_setting
    value = _float_setting(text)
    assert math.isnan(value) if expected == "nan" else value == expected
    config = options_file(tmp_path, f"unstickmex = {text}\nunstickmelevel = z.nw\n")
    assert config.unstickmelevel == "z.nw"


def test_a_nan_gani_flag_does_not_raise():
    from pygserver.gs2 import parse_gani
    assert parse_gani("GANI0001\nCONTINUOUS nan(1)\nLOOP 1e999\n")["loop"] is False


def conn(pid, name, kind, logged_in=True, loaded=False):
    from pygserver.protocol.constants import PLTYPE
    return SimpleNamespace(id=pid, account_name=name, logged_in=logged_in,
                           connection_type=getattr(PLTYPE, kind),
                           account_loaded=loaded, disconnect=AsyncMock(),
                           send_raw=AsyncMock())


def lookup_server(*connections):
    from pygserver.server import GameServer
    server = GameServer.__new__(GameServer)
    server.players = {c.id: c for c in connections}
    return server


def test_typed_lookups_follow_server_getplayer():
    """Server::getPlayer(id/account, type) (Server.h:637-666): only connections
    of the given types, and only logged-in ones."""
    from pygserver.lookup import player_by_id, player_by_name
    from pygserver.protocol.constants import PLTYPE
    rc_conn = conn(1, "staff", "RC")
    client = conn(2, "staff", "CLIENT")
    half = conn(3, "half", "CLIENT", logged_in=False)
    server = lookup_server(rc_conn, client, half)
    assert server.get_player_by_name("STAFF") is rc_conn          # untyped: first
    assert player_by_name(server, "staff", PLTYPE.ANYCLIENT) is client
    assert player_by_name(server, "staff", PLTYPE.ANYRC) is rc_conn
    assert player_by_name(server, "half", PLTYPE.ANYCLIENT) is None
    assert player_by_id(server, 1, PLTYPE.ANYCLIENT) is None
    assert player_by_id(server, 1, PLTYPE.ANYPLAYER) is rc_conn
    assert player_by_id(server, 3, PLTYPE.ANYPLAYER) is None


def reset_rc(tmp_path, *connections):
    from pygserver.account import AccountManager, RCRight
    from pygserver.rc import RCManager, RCSession
    server = lookup_server(*connections)
    server.account_manager = AccountManager(server, str(tmp_path / "accounts"))
    account = server.account_manager.create_account("staff")
    account.rupees = 77
    server.account_manager.save_account(account)
    server.account_manager._save_executor.submit(lambda: None).result()
    manager = RCManager(server)
    manager._broadcast_rc_message = AsyncMock()
    issuer = connections[0]
    session = RCSession(player=issuer, rights=RCRight.RESETATTRIBUTES)
    manager._sessions[issuer.id] = session
    run(manager.handle_packet(issuer, PLI.RC_PLAYERPROPSRESET, b"staff"))
    server.account_manager._save_executor.submit(lambda: None).result()
    return server


def test_resetting_your_own_account_from_rc_drops_nobody(tmp_path):
    """(a) PlayerRCPackets.cpp:577 looks up PLTYPE_ANYCLIENT only: the issuing
    RC is never the target."""
    rc_conn = conn(1, "staff", "RC")
    server = reset_rc(tmp_path, rc_conn)
    rc_conn.disconnect.assert_not_awaited()
    assert server.account_manager.get_account("staff", reload=True).rupees == 0


def test_reset_drops_the_game_client_not_the_earlier_rc(tmp_path):
    """(b) An RC registered before the game client: the client (loaded
    account) is dropped unsaved, the RC stays."""
    rc_conn = conn(1, "staff", "RC")
    client = conn(2, "staff", "CLIENT", loaded=True)
    server = reset_rc(tmp_path, rc_conn, client)
    rc_conn.disconnect.assert_not_awaited()
    client.disconnect.assert_awaited_once()
    assert client.account_loaded is False


def rc_with(connections, rights):
    from pygserver.rc import RCManager, RCSession
    server = lookup_server(*connections)
    server.account_manager = MagicMock()
    manager = RCManager(server)
    issuer = connections[0]
    manager._sessions[issuer.id] = RCSession(player=issuer, rights=rights)
    return server, manager, issuer


def test_rc_disconnect_and_warp_take_the_reference_types():
    """RC_DISCONNECTPLAYER: PLTYPE_ANYPLAYER (:241); RC_WARPPLAYER:
    getPlayer<PlayerClient> (:805), so never an RC."""
    from pygserver.account import RCRight
    issuer = conn(1, "admin", "RC")
    other_rc = conn(2, "other", "RC")
    server, manager, _ = rc_with([issuer, other_rc], 0xFFFFF)
    run(manager.handle_packet(issuer, PLI.RC_DISCONNECTPLAYER,
                              PacketBuilder().write_gshort(2).build()))
    other_rc.disconnect.assert_awaited()
    other_rc.warp = AsyncMock()
    run(manager.handle_packet(issuer, PLI.RC_WARPPLAYER,
                              PacketBuilder().write_gshort(2).write_gchar(10)
                              .write_gchar(10).write_string("x.nw").build()))
    other_rc.warp.assert_not_awaited()


def test_rc_props_get3_and_set2_by_name_skip_rc_connections():
    """PLTYPE_ANYCLIENT (:541, :636)."""
    issuer = conn(1, "admin", "RC")
    server, manager, _ = rc_with([issuer], 0xFFFFF)
    from pygserver.lookup import player_by_name
    from pygserver.protocol.constants import PLTYPE
    assert player_by_name(server, "admin", PLTYPE.ANYCLIENT) is None
    manager._build_rc_player_props_packet = MagicMock(return_value=b"p\n")
    run(manager.handle_packet(issuer, PLI.RC_PLAYERPROPSGET3,
                              PacketBuilder().write_gstring("admin").build()))
    manager._build_rc_player_props_packet.assert_not_called()


def test_claim_pker_and_hurt_only_find_game_clients():
    """PlayerClientPackets.cpp:416 (CLAIMPKER) and :836 (HURTPLAYER):
    PLTYPE_ANYCLIENT, so an RC with the id is never credited or hurt."""
    from pygserver.handlers.misc import MiscHandlers
    rc_conn = conn(5, "rcguy", "RC")
    rc_conn.flags = {}
    rc_conn.level = "lvl"
    victim = conn(6, "victim", "CLIENT")
    victim.server = server = lookup_server(rc_conn, victim)
    victim.pending_revive = True
    victim.kill_credited = False
    server.combat_manager = SimpleNamespace(credit_kill=AsyncMock(), apply_damage=AsyncMock())
    run(MiscHandlers._handle_claim_pker(victim, PacketBuilder().write_gshort(5).build()))
    assert rc_conn.flags == {}
    server.combat_manager.credit_kill.assert_not_awaited()

    from pygserver.combat import CombatManager
    manager = CombatManager.__new__(CombatManager)
    manager.server = server
    manager.apply_damage = AsyncMock()
    attacker = conn(7, "att", "CLIENT")
    attacker.level = "lvl"
    run(manager.handle_hurt_player(attacker, 5, 2, 64, 64))
    manager.apply_damage.assert_not_awaited()


# -- second review: mid-login reset, trigger gate, coordinates, bans -----------------

def test_reset_drops_a_client_still_logging_in_and_blocks_its_save(tmp_path):
    """PlayerRCPackets.cpp:577, :614-619: the game client is dropped with
    loaded false; one between logged_in and account_loaded included, and its
    login can no longer turn the save on (player_login.py)."""
    from pygserver.account import AccountManager
    rc_conn = conn(1, "staff", "RC")
    client = conn(2, "staff", "CLIENT", logged_in=True, loaded=False)
    server = reset_rc(tmp_path, rc_conn, client)
    client.disconnect.assert_awaited_once()
    assert client.account_save_blocked is True
    client.account_loaded = not getattr(client, "account_save_blocked", False)
    assert client.account_loaded is False
    assert not AccountManager.player_state_saveable(client)


def test_reset_drops_every_client_holding_the_account(tmp_path):
    rc_conn = conn(1, "staff", "RC")
    a = conn(2, "staff", "CLIENT", loaded=True)
    b = conn(3, "staff", "CLIENT", logged_in=False, loaded=False)
    b.account_attached = True                       # account copied, not logged in yet
    reset_rc(tmp_path, rc_conn, a, b)
    a.disconnect.assert_awaited_once()
    b.disconnect.assert_awaited_once()
    assert a.account_save_blocked and b.account_save_blocked


def test_a_completed_login_after_a_reset_stays_unsaved():
    """player_login.py: account_loaded follows the block."""
    import inspect
    from pygserver import player_login
    source = inspect.getsource(player_login.LoginService.complete_login)
    assert "account_loaded = not getattr(player, 'account_save_blocked', False)" in source


def test_props_set_by_name_reaches_a_client_still_logging_in():
    """PlayerRCPackets.cpp:636: the edit goes to the connection holding the
    account, so its later save carries the edit instead of undoing it."""
    from pygserver.lookup import clients_holding_account
    client = conn(2, "staff", "CLIENT", logged_in=False)
    client.account_attached = True
    server = lookup_server(conn(1, "staff", "RC"), client)
    assert clients_holding_account(server, "STAFF") == [client]
    client.account_attached = False
    assert clients_holding_account(server, "staff") == []


def trigger_server(serverside=True):
    from pygserver.server import GameServer
    server = GameServer.__new__(GameServer)
    server.config = SimpleNamespace(serverside=serverside)
    server.gs2_manager = None
    server.npc_manager = SimpleNamespace(_npcs={})
    return server


@pytest.mark.parametrize("action", ["ServerSide,x", " serverside ,x", "servernpc,missing,1",
                                    "serverfoo,1", "serverside", "SERVERNPC"])
def test_every_server_action_is_consumed_with_the_npc_server(action):
    """PlayerClientPackets.cpp:1081-1082 (trimmed, lower-cased name),
    TriggerCommandHandlers.cpp:30-58 (serverside/servernpc return true),
    :1312-1319 (any other `server...` goes to the control NPC)."""
    player = SimpleNamespace(level=None)
    assert run(trigger_server().handle_trigger_action(player, 0, 0, action)) is True
    assert run(trigger_server(False).handle_trigger_action(player, 0, 0, action)) is False


def test_the_client_gate_takes_the_lowercased_name(tmp_path, clock):
    server = two_levels(tmp_path)
    player = loaded_player(server)
    run(player.warp("a.nw", 30, 30))
    server.handle_trigger_action = AsyncMock(return_value=True)
    body = PacketBuilder().write_gint3(0).write_gchar(60).write_gchar(60).write_bytes(
        b"ServerFoo,1").build()
    server.broadcast_to_level = AsyncMock()
    run(player._dispatch_packet(PLI.TRIGGERACTION, body))
    server.handle_trigger_action.assert_awaited_once()
    server.broadcast_to_level.assert_not_awaited()


@pytest.mark.parametrize("key", ["startx", "starty", "unstickmex", "unstickmey"])
@pytest.mark.parametrize("text", ["nan", "inf", "-infinity", "nan(7)"])
def test_configured_coordinates_are_always_finite(tmp_path, key, text):
    config = options_file(tmp_path, f"{key} = {text}\n")
    attr = {"startx": "start_x", "starty": "start_y"}.get(key, key)
    assert getattr(config, attr) == 0.0


def test_a_warp_to_a_non_finite_position_is_refused(tmp_path, clock):
    server = two_levels(tmp_path)
    player = loaded_player(server)
    run(player.warp("a.nw", 30, 30))
    player.send_raw.reset_mock()
    for x, y in ((math.nan, 1), (1, math.inf), ("x", 1)):
        run(player.warp("b.nw", x, y))
    assert (player.level.name, player.x, player.y) == ("a.nw", 30, 30)
    assert player.send_raw.await_count == 0


def ban_rc(tmp_path, packet_id, payload, rights):
    from pygserver.account import AccountManager
    from pygserver.rc import RCManager, RCSession
    rc_conn = conn(1, "admin", "RC")
    client = conn(2, "target", "CLIENT", loaded=True)
    server = lookup_server(rc_conn, client)
    server.account_manager = AccountManager(server, str(tmp_path / "accounts"))
    server.account_manager.create_account("target")
    server.account_manager._save_executor.submit(lambda: None).result()
    manager = RCManager(server)
    manager._broadcast_rc_message = AsyncMock()
    manager._sessions[1] = RCSession(player=rc_conn, rights=rights)
    run(manager.handle_packet(rc_conn, packet_id, payload))
    return server, manager, client


def test_a_ban_drops_the_online_client(tmp_path):
    """PlayerRCPackets.cpp:1063, :1083-1088."""
    from pygserver.account import RCRight
    payload = (PacketBuilder().write_gstring("target").write_gchar(1)
               .write_string("spam").build())
    server, manager, client = ban_rc(tmp_path, PLI.RC_PLAYERBANSET, payload, RCRight.BAN)
    client.disconnect.assert_awaited_once_with("admin has banned you.  Reason: spam")
    assert getattr(client, "account_save_blocked", False) is False
    manager._broadcast_rc_message.assert_awaited_with("admin has set the ban of target")


def test_an_unban_or_a_refused_ban_drops_nobody(tmp_path):
    from pygserver.account import RCRight
    unban = (PacketBuilder().write_gstring("target").write_gchar(0).build())
    _, _, client = ban_rc(tmp_path, PLI.RC_PLAYERBANSET, unban, RCRight.BAN)
    client.disconnect.assert_not_awaited()
    ban = (PacketBuilder().write_gstring("target").write_gchar(1).build())
    _, _, client = ban_rc(tmp_path, PLI.RC_PLAYERBANSET, ban, 0)
    client.disconnect.assert_not_awaited()


def account_set(banned):
    return (PacketBuilder().write_gstring("target").write_gstring("")
            .write_gstring("e@x").write_gchar(int(banned)).write_gchar(0)
            .write_gchar(0).write_gstring("main").write_gstring("a,b").build())


def test_an_account_set_ban_drops_the_client_unsaved(tmp_path):
    """PlayerRCPackets.cpp:758-766: with the ban right; setLoaded(false)."""
    from pygserver.account import RCRight
    server, manager, client = ban_rc(tmp_path, PLI.RC_ACCOUNTSET, account_set(True),
                                     RCRight.BAN | RCRight.MODIFYSTAFFACCOUNT)
    client.disconnect.assert_awaited_once_with("admin has banned you.  Reason: a\rb")
    assert client.account_save_blocked is True
    manager._broadcast_rc_message.assert_awaited_with("admin has modified the account: target")
    _, _, client = ban_rc(tmp_path / "2", PLI.RC_ACCOUNTSET, account_set(True),
                          RCRight.MODIFYSTAFFACCOUNT)
    client.disconnect.assert_not_awaited()
