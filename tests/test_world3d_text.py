"""The 3D text channel's script traffic (our extension): trigger routing by kind, weapon pushes
and requests, flag and weapon-text mirroring, hostile client text, the `sendtext` flood and the
`weapons3d` world key."""
import asyncio
import json
import logging
import os
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import ControlObject, Link3D, TextChannelMessage, textproto  # noqa: E402

from pygserver.config import ServerConfig  # noqa: E402
from pygserver.world3d import textchannel  # noqa: E402
from pygserver.world3d.config3d import World3DError, parse_world3d  # noqa: E402

from .test_world3d import (A1, FLAT_WORLD, Clock, FakePlayer, FakeServer, Pump, _ready, make_world)  # noqa: E402


def world_with(weapons3d, scripts, owned=("Bow",)):
    """A linked world whose server holds ``scripts`` (name -> bytecode)."""
    d = parse_world3d(json.dumps(dict(FLAT_WORLD, weapons3d=list(weapons3d))))
    clock, server, world, ep, tr = make_world(d)
    server.gs2_manager = SimpleNamespace(get_weapon=lambda n: scripts.get(n.lower()))
    pump = Pump(clock, ep, tr)
    alice = server.login(world, 2, "alice")
    alice.weapons = list(owned)
    pump.add(A1, "alice")
    return clock, server, world, pump, alice


def script(name, size=200, mod_time=1700000000.0, code=None):
    return SimpleNamespace(name=name, bytecode=code if code is not None else bytes(range(256))[:size] * 1,
                           mod_time=mod_time)


def messages(pump, addr=A1):
    out = []
    for e in pump.events[addr]:
        if isinstance(e, TextChannelMessage):
            out.append(Link3D.parse_text_message(e))
        elif isinstance(e, ControlObject):
            out.append("control")
    return out


async def linked(pump, seconds=30):
    await pump.run(seconds, until=lambda: _ready(pump, A1))
    assert _ready(pump, A1)


# -- routing by kind -------------------------------------------------------------------------


@pytest.mark.parametrize("line, action", [
    ("t weapon,Shop,buy,3", "serverside,Shop,buy,3"),
    ("t gui,Shop,buy", "serverside,Shop,buy"),
    ("t npc,Guard,hello,a", "servernpc,Guard,hello,a"),
])
async def test_triggers_route_by_kind_to_the_tcp_dispatch_without_relay(line, action):
    clock, server, world, pump, alice = world_with([], {})
    await linked(pump)
    pump.clients[A1].send_text_line(line)
    await pump.run(2, until=lambda: alice._dispatch_trigger_action.await_count)
    alice._dispatch_trigger_action.assert_awaited_once_with(30.0, 30.5, action, relay=False)
    assert world.text.stats.triggers == 1


async def test_rc_and_torque_kinds_are_dropped_and_counted_and_unknown_kinds_apart():
    clock, server, world, pump, alice = world_with([], {})
    await linked(pump)
    for line in ("t rc,a,b", "t torque,a,b", "t torque,a", "t bogus,a,b"):
        pump.clients[A1].send_text_line(line)
        await pump.run(0.5)
    await pump.run(1)
    assert alice._dispatch_trigger_action.await_count == 0
    st = world.text.stats
    assert (st.dropped_triggers, st.unknown_kinds, st.triggers) == (3, 1, 0)


async def _real_trigger_world(tmp_path, serverside):
    from pygserver.level import Level
    from pygserver.player import Player
    from pygserver.server import GameServer
    server = GameServer(ServerConfig(base_dir=str(tmp_path), serverside=serverside))
    level = Level("room.nw")
    server.world.add_level(level)
    player = Player(server, 2, AsyncMock(), MagicMock())
    player.level, player.logged_in, player.x, player.y = level, True, 10.0, 12.0
    peer = SimpleNamespace(id=3, level=level, flags={}, logged_in=True, send_raw=AsyncMock())
    level.add_player(player)
    level.add_player(peer)
    server.players[2], server.players[3] = player, peer
    seen = []
    real = server.handle_trigger_action

    async def spy(p, x, y, action, from_script=False):
        seen.append((p.id, x, y, action))
        return await real(p, x, y, action, from_script)
    server.handle_trigger_action = spy
    server.npc_manager.on_trigger_action = AsyncMock()
    return server, player, peer, seen


@pytest.mark.parametrize("serverside", [True, False])
async def test_the_text_trigger_takes_the_tcp_path_of_the_account_minus_the_level_relay(tmp_path, serverside):
    from pygserver.protocol.packets import build_trigger_action_body
    server, player, peer, seen = await _real_trigger_world(tmp_path, serverside)
    d = parse_world3d(json.dumps(FLAT_WORLD))
    world = __import__("pygserver.world3d.world3d", fromlist=["World3D"]).World3D(server, d)
    session = SimpleNamespace(player=player)
    world.sessions[2] = session
    # TCP: the same action text in a PLI_TRIGGERACTION body.
    await player._handle_trigger_action(build_trigger_action_body(0, 10.0, 12.0, "serverside,Shop,buy,3"))
    tcp_calls, tcp_relayed = list(seen), peer.send_raw.await_count
    server.npc_manager.on_trigger_action.reset_mock()
    seen.clear()
    peer.send_raw.reset_mock()
    # 3D text channel.
    await world.text._trigger(player, textproto.Trigger("weapon", "Shop", ("buy", "3")))
    assert seen == tcp_calls == [(2, 10.0, 12.0, "serverside,Shop,buy,3")]    # same checks, same action
    assert peer.send_raw.await_count == 0                                    # never shown to the level
    if serverside:
        assert tcp_relayed == 0
    else:
        assert tcp_relayed == 1                                              # the TCP path does relay here
        server.npc_manager.on_trigger_action.assert_awaited_once()           # the NPC path is shared


# -- weapons ---------------------------------------------------------------------------------


async def test_weapons_follow_the_control_object_in_order_once_per_link():
    sc = {"daynight3d": script("DayNight3D", 300, mod_time=1700000123.9)}
    clock, server, world, pump, alice = world_with(["DayNight3D", "NotHeld", "NoCode"], sc,
                                                   owned=("Bow",))
    sc["nocode"] = script("NoCode", code=b"")
    await linked(pump)
    await pump.run(3)
    msgs = messages(pump)
    kinds = [type(m).__name__ if m != "control" else "control" for m in msgs]
    assert kinds == ["control", "AddWeapon", "WeaponScript"] or kinds == ["SetMaterials", "control", "AddWeapon",
                                                                           "WeaponScript"][-3:]
    add, body = msgs[-2], msgs[-1]
    assert (add.name, add.stamp) == ("DayNight3D", 1700000123)
    assert body.name == "DayNight3D" and body.data == sc["daynight3d"].bytecode
    # The client asking for it again, or later pushes, add nothing.
    pump.clients[A1].send_text_line("w DayNight3D")
    await pump.run(3)
    assert len(messages(pump)) == len(msgs)
    st = world.text.stats
    assert (st.weapons_pushed, st.weapons_skipped, st.weapon_requests_ignored) == (1, 2, 1)
    assert alice.weapons == ["Bow"]            # a 3D weapon is never an account weapon


async def test_a_weapon_without_bytecode_is_skipped_with_one_log_line(caplog):
    sc = {"gsone": script("GsOne", code=b"")}
    clock, server, world, pump, alice = world_with(["GsOne"], sc, owned=("GsOne",))
    with caplog.at_level(logging.INFO, logger="pygserver.world3d.textchannel"):
        await linked(pump)
        await pump.run(3)
    lines = [r for r in caplog.records if "no GS2 bytecode" in r.getMessage()]
    assert len(lines) == 1 and "gsone" in lines[0].getMessage()
    assert [m for m in messages(pump) if isinstance(m, (textproto.AddWeapon, textproto.WeaponScript))] == []


async def test_a_w_request_is_answered_for_listed_weapons_only_once_and_never_adds_an_account_weapon():
    sc = {"later": script("Later", 50), "other": script("Other", 50)}
    clock, server, world, pump, alice = world_with(["Later"], sc, owned=("Bow",))
    await linked(pump)
    await pump.run(2)
    got = [m for m in messages(pump) if isinstance(m, (textproto.AddWeapon, textproto.WeaponScript))]
    assert [(type(m).__name__, m.name) for m in got] == [("AddWeapon", "Later"), ("WeaponScript", "Later")]
    for line in ("w Later", "w later", "w Other"):    # sent already, sent already, not listed
        pump.clients[A1].send_text_line(line)
        await pump.run(0.5)
    await pump.run(3)
    got = [m for m in messages(pump) if isinstance(m, (textproto.AddWeapon, textproto.WeaponScript))]
    assert len(got) == 2
    assert world.text.stats.weapon_requests_ignored == 3
    assert alice.weapons == ["Bow"]


async def test_replacing_the_link_does_not_send_the_whole_push_again_inside_the_window():
    """The push budget belongs to the account over a time window, not to the link."""
    sc = {("w%d" % i): script("W%d" % i, code=bytes([i + 1]) * 60000) for i in range(8)}
    names = ["W%d" % i for i in range(8)]
    clock, server, world, pump, alice = world_with(names, sc, owned=("Bow",))
    await linked(pump)
    await pump.run(400.0, until=lambda: world.text.stats.weapons_pushed + world.text.stats.weapons_skipped == 8)
    first = world.text.stats.push_bytes
    assert first >= 360000
    for n in range(2):                                   # two reconnects in a row
        addr = ("127.0.0.1", 40010 + n)
        pump.add(addr, "alice")
        await pump.run(20, until=lambda: _ready(pump, addr))
        await pump.run(30.0)
    # 1 MiB per account per window in all: the first push plus at most what is left, never 3 times it.
    assert world.text.stats.push_bytes <= textchannel.MAX_ACCOUNT_PUSH_BYTES
    assert world.text.stats.push_bytes < 3 * first


async def test_a_failed_send_spends_no_budget_and_the_retry_spends_it_once():
    sc = {"w": script("W", code=b"q" * 20000)}
    clock, server, world, pump, alice = world_with(["W"], sc, owned=("Bow",))
    await linked(pump)
    await pump.run(2)
    session = world.sessions[2]
    session.weapon_queue.clear()
    ledger = world.text.account_ledger("alice")
    ledger.bucket.has(clock.t, 0)                            # refill to now; the pump below adds none
    ledger_before = (ledger.bucket.tokens, ledger.window_bytes)
    real = session.link.send_message
    session.link.send_message = lambda m: False              # the link queue is full
    session.weapon_queue.append("w")
    for _ in range(10):
        world.text.pump(session, clock.t)
    assert (ledger.bucket.tokens, ledger.window_bytes) == ledger_before
    sent = []
    session.link.send_message = lambda m: (sent.append(m), len(sent) % 2 == 1)[1]   # first accepted, second not
    world.text.pump(session, clock.t)
    assert len(sent) == 2 and (ledger.bucket.tokens, ledger.window_bytes) == ledger_before
    session.link.send_message = real                          # retry succeeds: spent exactly once
    world.text.pump(session, clock.t)
    assert ledger.window_bytes == ledger_before[1] + 20000
    assert ledger.bucket.tokens == pytest.approx(ledger_before[0] - 20000, abs=1)


async def test_pushed_script_bytes_are_bounded_per_link_and_per_second():
    big = {("w%02d" % i): script("W%02d" % i, code=bytes([i + 1]) * 60000) for i in range(20)}
    names = ["W%02d" % i for i in range(20)]
    clock, server, world, pump, alice = world_with(names, big, owned=names)
    await linked(pump)
    await pump.run(1.0)
    first_second = world.text.stats.push_bytes
    # At most the burst plus one second of rate in the first second after the push began.
    assert 0 < first_second <= textchannel.PUSH_BYTES_BURST + textchannel.PUSH_BYTES_PER_S
    await pump.run(600.0, until=lambda: world.text.stats.weapons_pushed + world.text.stats.weapons_skipped == 20)
    st = world.text.stats
    assert st.push_bytes <= textchannel.MAX_ACCOUNT_PUSH_BYTES
    assert st.weapons_pushed == 17 and st.weapons_skipped == 3          # 17 * 60000 <= 1 MiB < 18 * 60000
    await pump.run(300.0, until=lambda: len(
        [m for m in messages(pump) if isinstance(m, textproto.WeaponScript)]) >= 17)     # still in flight
    scripts = [m for m in messages(pump) if isinstance(m, textproto.WeaponScript)]
    assert len(scripts) == 17 and all(len(m.data) == 60000 for m in scripts)


async def test_an_oversize_script_is_skipped():
    sc = {"huge": script("Huge", code=b"x" * (textchannel.MAX_PUSH_SCRIPT_BYTES + 1))}
    clock, server, world, pump, alice = world_with(["Huge"], sc, owned=("Huge",))
    await linked(pump)
    await pump.run(2)
    assert world.text.stats.weapons_skipped == 1 and world.text.stats.weapons_pushed == 0


# -- flags and weapon-addressed text -------------------------------------------------------------


async def test_flags_the_server_sends_are_mirrored_and_server_flags_get_the_readable_prefix():
    clock, server, world, pump, alice = world_with([], {})
    await linked(pump)
    alice.flags = {}
    world.mirror_flag(alice, "client.quest", "3")
    world.mirror_flag(alice, "client.bare", True)
    world.mirror_flag(alice, "client.quest", None)
    world.mirror_server_flag("server.clock", "12")
    world.mirror_server_flag("serverr.mood", "calm")
    world.mirror_server_flag("server.clock", None)
    world.mirror_flag(SimpleNamespace(id=99), "client.x", "1")            # no link: nothing
    world.mirror_flag(FakePlayer(2, "alice"), "client.imposter", "1")     # not the linked object
    await pump.run(2)
    got = [m for m in messages(pump) if isinstance(m, (textproto.FlagSetMsg, textproto.FlagUnsetMsg))]
    assert got == [textproto.FlagSetMsg("client.quest", "3"), textproto.FlagSetMsg("client.bare", None),
                   textproto.FlagUnsetMsg("client.quest"), textproto.FlagSetMsg("serverr.clock", "12"),
                   textproto.FlagSetMsg("serverr.mood", "calm"), textproto.FlagUnsetMsg("serverr.clock")]


async def test_a_flag_with_text_the_channel_cannot_carry_is_counted_not_sent():
    clock, server, world, pump, alice = world_with([], {})
    await linked(pump)
    world.mirror_flag(alice, "client.a", "line\nbreak")
    world.mirror_flag(alice, "bad,name", "1")
    assert world.text.stats.flags_mirror_refused == 2 and world.text.stats.flags_mirrored == 0


async def test_existing_flags_are_sent_when_the_control_object_arrives():
    clock, server, world, pump, alice = world_with([], {})
    alice.flags = {"client.saved": "7"}
    server.server_flags = {"server.open": "1", "serverr.mood": "calm"}
    await linked(pump)
    await pump.run(2)
    got = [m for m in messages(pump) if isinstance(m, textproto.FlagSetMsg)]
    assert got == [textproto.FlagSetMsg("client.saved", "7"), textproto.FlagSetMsg("serverr.open", "1"),
                   textproto.FlagSetMsg("serverr.mood", "calm")]


async def test_client_flag_lines_reach_the_tcp_flag_handler_through_the_codec():
    clock, server, world, pump, alice = world_with([], {})
    await linked(pump)
    pump.clients[A1].send_text_line("s client.seen=hello, world=1")
    await pump.run(2, until=lambda: alice._handle_flag_set.await_count)
    alice._handle_flag_set.assert_awaited_once_with(b"client.seen=hello, world=1")


async def test_server_text_for_a_weapon_reaches_the_link_as_a_weapon_message():
    clock, server, world, pump, alice = world_with([], {})
    await linked(pump)
    world.mirror_server_text(alice, ["-Serverlist_Chat", "irc", "privmsg", "bob", "#c", "hi"])
    world.mirror_server_text(alice, ["", "irc", "x"])           # no weapon: never an untyped message
    world.mirror_server_text(alice, ["W"])                      # too few fields
    await pump.run(2)
    got = [m for m in messages(pump) if isinstance(m, textproto.WeaponText)]
    assert got == [textproto.WeaponText("-Serverlist_Chat", "irc", "privmsg", b"bob,#c,hi")]
    assert world.text.stats.texts_mirrored == 1


async def test_irc_text_to_a_player_with_a_link_is_mirrored_and_without_one_is_not(monkeypatch):
    from pygserver.irc import IrcManager
    clock, server, world, pump, alice = world_with([], {})
    await linked(pump)
    alice.send_raw = AsyncMock()
    server.enable3d, server.world3d = True, world
    server.get_player = lambda pid: alice
    mgr = IrcManager(server)
    await mgr._send_text(alice, ["-Serverlist_Chat", "irc", "join", "#lobby"])
    alice.send_raw.assert_awaited_once()
    await pump.run(2)
    got = [m for m in messages(pump) if isinstance(m, textproto.WeaponText)]
    assert [(m.weapon, m.s2, m.s3, m.data) for m in got] == [("-Serverlist_Chat", "irc", "join", b"#lobby")]
    server.enable3d = False                                    # 3D off: only the TCP packet
    await mgr._send_text(alice, ["-Serverlist_Chat", "irc", "join", "#two"])
    await pump.run(2)
    assert len([m for m in messages(pump) if isinstance(m, textproto.WeaponText)]) == 1


# -- hostile client text -----------------------------------------------------------------------------


async def test_hostile_client_text_is_refused_by_the_codec_and_counted():
    clock, server, world, pump, alice = world_with([], {})
    await linked(pump)
    s = world.sessions[2]
    clock.t += 100

    async def send(data):
        clock.t += 1
        await world.text.handle(s, SimpleNamespace(s1="", s2="events", s3="", data=data))

    await send(b"s a\x00b=1\nw x\x01\nt torque,\x7f,1\n" + b"s " + b"x" * 300)
    await send(b"o Thing,1,2\ng getclass,Foo\ng getgani,bar\nq what\n\n")
    await send(b"s noequals\nt kindonly\nt BAD KIND,a\nt weapon,a b ,c\ns =novalue\nw ")
    await send(b"\xff\xfe\x80\x9f")
    await send(b"s ok=1\n" * 15 + b"s last=1")                     # 16 lines: accepted
    await send(b"s ok=1\n" * 16)                                   # 17 with the empty tail: refused whole
    st = world.text.stats
    assert (st.object_lines, st.getclass_lines) == (1, 2)
    assert st.line_refusals["bad_char"] >= 4 and st.line_refusals["too_long"] == 1
    assert st.line_refusals["malformed"] >= 2 and st.line_refusals["bad_kind"] >= 1
    assert st.line_refusals["bad_name"] >= 1
    assert alice._handle_flag_set.await_count == 16 and st.refused == 1
    assert alice._dispatch_trigger_action.await_count == 0


# -- the client's own `sendtext` -----------------------------------------------------------------


@pytest.mark.parametrize("request_op", [False, True])
async def test_a_script_sendtext_the_server_does_not_serve_is_a_cheap_no_op_ten_a_second_for_a_minute(
        caplog, request_op):
    """The hosted 3D server's player script reports `sendtext("g3dplayer","state","seq,x,y,z,h,pose")`
    about ten times a second over TCP: 600 packets, none an error, none logged, none answered."""
    from pygserver.irc import IrcManager, gtokenize
    from pygserver.protocol.constants import PLI
    server = MagicMock()
    mgr = IrcManager(server)
    player = SimpleNamespace(id=2, account_name="alice", send_raw=AsyncMock())
    before = (dict(mgr.channels), set(mgr.sessions))
    cpu_start = time.process_time()
    with caplog.at_level(logging.INFO):
        for i in range(600):
            text = gtokenize(["-G3D/Player", "g3dplayer", "state", "%d,1.0,2.0,3.0,0.5,12" % (1000 + i)])
            if request_op:
                await mgr.handle_request_text(player, text)
            else:
                await mgr.handle_send_text(player, text)
    # Cost: 600 packets, about a minute of play, must stay a rounding error (about 10 ms measured).
    assert time.process_time() - cpu_start < 0.5
    assert caplog.records == []
    player.send_raw.assert_not_awaited()
    assert (dict(mgr.channels), set(mgr.sessions)) == before
    # The packet handlers reach the same code and return None.
    assert PLI.SENDTEXT != PLI.REQUESTTEXT


async def test_the_player_packet_handler_for_unknown_sendtext_does_not_raise():
    from pygserver.handlers.misc import MiscHandlers
    from pygserver.irc import IrcManager, gtokenize
    server = MagicMock()
    server.irc_manager = IrcManager(server)
    me = SimpleNamespace(server=server, account_name="alice", send_raw=AsyncMock())
    body = gtokenize(["-G3D/Player", "g3dplayer", "state", "1,2,3,4,5,6"]).encode("latin-1")
    for _ in range(600):
        assert await MiscHandlers._handle_send_text(me, body) is None
        assert await MiscHandlers._handle_request_text(me, body) is None
    me.send_raw.assert_not_awaited()


# -- weapons3d in the world file --------------------------------------------------------------------


def _world(**extra):
    return parse_world3d(json.dumps(dict(FLAT_WORLD, **extra)))


def test_weapons3d_defaults_to_nothing_and_keeps_its_names():
    assert _world().weapons3d == ()
    assert _world(weapons3d=["A", "B c"]).weapons3d == ("A", "B c")


@pytest.mark.parametrize("value", [
    "A", ["A", "a"], [""], ["a,b"], ["a=b"], [" a"], ["a "], ["x" * 65], [1], [None], ["tab\t"], ["café"],
    ["w%d" % i for i in range(65)], {"a": 1}, True,
])
def test_weapons3d_refuses_bad_values(value):
    with pytest.raises(World3DError):
        _world(weapons3d=value)


def _example_weapon_source():
    root = os.path.join(os.path.dirname(__file__), "..")
    return open(os.path.join(root, "weapons", "weaponDayNight3D.txt"), encoding="latin-1").read()


def test_the_example_world_lists_a_weapon_the_server_has_and_it_compiles():
    from pygserver.world3d.config3d import load_world3d
    root = os.path.join(os.path.dirname(__file__), "..")
    d = load_world3d(ServerConfig(base_dir=root, enable3d=True).resolve_world3d_path())
    assert d.weapons3d == ("DayNight3D", "GuiDemo3D")
    src = _example_weapon_source()
    assert "REALNAME DayNight3D" in src and "MissionGroup" in src
    assert "client." not in src                  # it sets no flag (flags are saved with the account)
    code = src.split("//#CLIENTSIDE", 1)[1]
    bare = "\n".join(line.split("//", 1)[0] for line in code.splitlines())
    assert not re.search(r"\bin\b", bare)                    # the dialect note: no `in` range tests
    from reborn_protocol.gs2.compiler import Gs2Compiler
    compiler = Gs2Compiler()
    if not compiler.available:
        pytest.skip("no gs2test compiler here")
    assert compiler.compile(code.rsplit("SCRIPTEND", 1)[0], "DayNight3D")


def test_the_example_weapons_own_table_is_pinned_so_a_copied_curve_cannot_slip_back_in():
    """24 hand-made rows (sky r, g, b, sun brightness), interpolated linearly by the hour."""
    src = _example_weapon_source()
    rows = [tuple(float(x) for x in m) for m in re.findall(
        r"\{(\d\.\d+), (\d\.\d+), (\d\.\d+), (\d\.\d+)\}", src)]
    assert len(rows) == 24
    assert rows[0] == (0.03, 0.04, 0.12, 0.00) and rows[6] == (0.42, 0.26, 0.26, 0.25)
    assert rows[12] == (0.35, 0.66, 0.96, 1.00) and rows[18] == (0.78, 0.42, 0.30, 0.30)
    assert rows[23] == (0.04, 0.05, 0.13, 0.00)
    outside = re.sub(r"\{\d\.\d+, \d\.\d+, \d\.\d+, \d\.\d+\}", "", src)
    assert "0.12" not in outside and "0.38" not in outside                      # no copied clamp constants
    assert "useskytextures" not in src and "0.6, 0.3" not in src


# -- granting at login ---------------------------------------------------------------------------


def test_there_is_no_login_grant_for_3d_weapons():
    from pygserver.player_login import LoginService
    assert not hasattr(LoginService, "_grant_weapons3d")


def test_a_2d_login_on_a_3d_server_receives_no_3d_weapon():
    from .test_server_options_1111 import login, make_server
    d = _world(weapons3d=["DayNight3D"])
    server = make_server(staff=())
    server.enable3d = True
    server.world3d = SimpleNamespace(definition=d, remember_login=MagicMock())
    server.gs2_manager.announce_weapon = AsyncMock()
    server.gs2_manager.get_weapon = lambda n: script("DayNight3D")
    player = login(server, "tester", 5)
    assert "daynight3d" not in [w.lower() for w in player.weapons]
    server.gs2_manager.announce_weapon.assert_not_awaited()
