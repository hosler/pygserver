"""Cross-play between 2D and 3D clients (world3d/bridge.py, ``world3dcrosssee``).

A real GameServer on a 2 x 2 gmap (c0 c1 / c2 c3) with real Players for both sides; the 3D side is a
World3D on the world derived from that gmap, with links made by ``World3D.attach`` and moves fed as
the link's ClientUpdate events (fake sessions, no UDP), plus one test through a real Link3D client.
"""
import asyncio
import json
import os
import subprocess
import sys
import textwrap
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import oob  # noqa: E402
from reborn_protocol.link3d.objects import section_bit  # noqa: E402
from reborn_protocol.link3d.server_link import ClientUpdate  # noqa: E402

from pygserver import tiletypes  # noqa: E402
from pygserver.baddy import BaddyManager, BaddyType  # noqa: E402
from pygserver.combat import CombatManager  # noqa: E402
from pygserver.config import ServerConfig  # noqa: E402
from pygserver.horse import HorseManager  # noqa: E402
from pygserver.items import ItemManager  # noqa: E402
from pygserver.level import Level  # noqa: E402
from pygserver.player import Player  # noqa: E402
from pygserver.protocol.constants import BDMODE, PLI, PLO, PLPROP, PLTYPE  # noqa: E402
from pygserver.protocol.packets import PacketReader, build_player_props  # noqa: E402
from pygserver.server import GameServer  # noqa: E402
from pygserver.world3d import bridge as bridge_mod  # noqa: E402
from pygserver.world3d import tilemap  # noqa: E402
from pygserver.world3d.bridge import (FOOT_X, FOOT_Y, PRESENCE_RULES, Bridge, client_props_body,  # noqa: E402
                                      direction_for_heading)
from pygserver.world3d.derive_cache import load_derived  # noqa: E402
from pygserver.world3d.world3d import World3D  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
_TRANSFORM, _CHAT, _NICK = section_bit(5), section_bit(9), section_bit(12)
WALL = next(i for i in range(512) if tiletypes.TILE_TYPES[i] == 22)
WATER = next(i for i in range(512) if tiletypes.TILE_TYPES[i] == 11)
NAMES = ["c0.nw", "c1.nw", "c2.nw", "c3.nw"]
MOD_TIME = 1_700_000_000


def run(coro):
    return asyncio.run(coro)


def write_world(root):
    root.mkdir(exist_ok=True)
    for name in NAMES + ["a.nw"]:
        (root / name).write_text(Level(name).serialize(), encoding="latin-1")
        os.utime(root / name, (MOD_TIME, MOD_TIME))      # the same level mod time in every world
    (root / "m.gmap").write_text('GRMAP001\nWIDTH 2\nHEIGHT 2\nLEVELNAMES\n"c0.nw","c1.nw",\n'
                                 '"c2.nw","c3.nw"\nLEVELNAMESEND\n')


def make_server(root, **options):
    options.setdefault("levels_dir", str(root))
    options.setdefault("gmaps", ["m.gmap"])
    options.setdefault("start_level", "c0.nw")
    server = GameServer(ServerConfig(base_dir=str(root), **options))
    server.item_manager = ItemManager(server)
    server.baddy_manager = BaddyManager(server)
    server.horse_manager = HorseManager(server)
    server.combat_manager = CombatManager(server)
    server.world.load_gmap(str(root / "m.gmap"))
    for name in NAMES + ["a.nw"]:
        server.world.add_level(Level.load(str(root / name)))
    return server


@pytest.fixture(scope="module")
def derived(tmp_path_factory):
    root = tmp_path_factory.mktemp("derive")
    write_world(root)
    server = make_server(root, enable3d=True, world3dsource="gmap:m")
    return load_derived(server.config, server.world, use_cache=False).definition


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class Rig:
    """A server with cross-play on: ``world`` (World3D), ``bridge`` and helpers."""

    def __init__(self, root, definition, window="", crosssee=True):
        self.server = make_server(root, enable3d=True, world3dsource="gmap:m", world3dwindow=window,
                                  world3dcrosssee=crosssee)
        self.clock = Clock()
        self.world = World3D(self.server, definition, clock=self.clock)
        self.server.world3d = self.world
        self.bridge = Bridge.for_server(self.server, self.world) if crosssee else None

    def player(self, pid, account, level="c0.nw", x=30.0, y=30.0, link=False):
        p = Player(self.server, pid, AsyncMock(), MagicMock())
        p.send_raw = AsyncMock()
        p.logged_in = True
        p.level_loaded = True
        p.account_name = account
        p.nickname = account
        p.connection_type = PLTYPE.CLIENT3
        p.session.writer = MagicMock()
        p.session.writer.get_extra_info = lambda key, pid=pid: ("127.0.0.1", 50000 + pid)
        self.server.players[pid] = p
        run(p.warp(level, x, y))
        p.send_raw.reset_mock()
        if link:
            self.world.remember_login(p, "pw")
            req = oob.ConnectRequest(0x400, (0, 0, 0, 0), oob.GAME_STRING, 24, 24, "pw", (account, ""))
            self.world.attach(p, req, ("127.0.0.1", 40000 + pid), self.clock.t)
        return p

    def tick(self, seconds=0.05):
        self.clock.t = round(self.clock.t + seconds, 6)
        run(self.world.service(self.clock.t, 100000))

    def settle(self, seconds=0.6):
        for _ in range(int(round(seconds / 0.05))):
            self.tick()

    def move(self, player, x, y, angle=None, chat=None, nick=None):
        """The link reports a move of its own object (what ServerLink emits as ClientUpdate)."""
        s = self.world.sessions[player.id]
        z = self.bridge.ground(x, y) if self.bridge else 0.0
        obj = replace(s.link.player, position=(x, y, z), axis=(0.0, 0.0, 1.0),
                      angle=s.angle if angle is None else angle)
        sections = _TRANSFORM
        if chat is not None:
            obj = replace(obj, chat=chat)
            sections |= _CHAT
        if nick is not None:
            obj = replace(obj, nickname=nick)
            sections |= _NICK
        self.world._on_move(s, ClientUpdate((x, y, z), sections, obj), self.clock.t)

    def walk(self, player, x, y, step=0.5, **kw):
        """Move in steps a real client would send (0.5 m per 50 ms tick)."""
        s = self.world.sessions[player.id]
        sx, sy = s.position[0], s.position[1]
        n = max(1, int(max(abs(x - sx), abs(y - sy)) / step + 0.999))
        for i in range(1, n + 1):
            self.move(player, sx + (x - sx) * i / n, sy + (y - sy) * i / n, **kw)
            self.tick()

    def seen(self, viewer, key):
        """The state of the object `key` the viewer's link holds, or None."""
        g = self.world.sessions[viewer.id].link._objects.get(key)
        return g.state if g is not None else None


def point(rig, local_x, local_y, cell=(0, 0)):
    return rig.bridge.point_for(local_x, local_y, cell)


def split(data):
    out, pos = [], 0
    while pos < len(data):
        end = data.index(b"\n", pos)
        out.append((data[pos] - 32, data[pos + 1:end]))
        pos = end + 1
    return out


def stream(player):
    return b"".join(c.args[0] for c in player.send_raw.await_args_list)


def props_of(body):
    from pygserver.protocol.packets import parse_player_props
    return parse_player_props(body)


@pytest.fixture
def rig(tmp_path, derived):
    write_world(tmp_path)
    return Rig(tmp_path, derived)


# -- option off: nothing changes ---------------------------------------------------------------------


OFF_SCRIPT = textwrap.dedent("""
    import asyncio, sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from pygserver.config import ServerConfig
    from pygserver.server import GameServer
    from pygserver.player import Player
    from pygserver.protocol.packets import build_player_props
    from pygserver.protocol.constants import PLPROP
    cases = [dict(), dict(enable3d=True), dict(enable3d=True, world3dcrosssee=True),
             dict(enable3d=True, world3dsource="gmap:m", world3dcrosssee=False)]
    for opts in cases:
        server = GameServer(ServerConfig(**opts))
        server.world3d = SimpleNamespace(definition=None, sessions={}, scene=None)
        server._attach_bridge3d()
        assert server.bridge3d is None, opts
        p = Player(server, 2, AsyncMock(), MagicMock())
        p.send_raw = AsyncMock()
        asyncio.run(p._handle_player_props(build_player_props({PLPROP.X2: 31.0})[1:-1]))
    assert "pygserver.world3d.bridge" not in sys.modules
    print("ok")
""")


def test_with_crosssee_off_or_a_file_world_the_bridge_is_never_imported():
    env = dict(os.environ, PYTHONPATH=str(REPO))
    out = subprocess.run([sys.executable, "-c", OFF_SCRIPT], capture_output=True, text=True, env=env,
                         cwd=str(REPO), timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().endswith("ok")


def test_the_option_parses_and_defaults_off(tmp_path):
    assert ServerConfig().world3dcrosssee is False
    (tmp_path / "config").mkdir()
    opts = tmp_path / "config" / "serveroptions.txt"
    opts.write_text("enable3d = true\nworld3dsource = gmap:m\nworld3dcrosssee = true\n")
    config = ServerConfig.from_file(str(opts))
    assert config.world3dcrosssee is True


def two_d_session(server, observer_id=3):
    """A 2D walker (2) crosses c0 -> c1 and chats; returns what the observer (3) received."""
    walker = Player(server, 2, AsyncMock(), MagicMock())
    observer = Player(server, observer_id, AsyncMock(), MagicMock())
    for p, name in ((walker, "walker"), (observer, "observer")):
        p.send_raw = AsyncMock()
        p.logged_in = p.level_loaded = True
        p.account_name = p.nickname = name
        p.connection_type = PLTYPE.CLIENT3
        server.players[p.id] = p
    run(observer.warp("c1.nw", 5.0, 30.0))
    run(walker.warp("c0.nw", 60.0, 30.0))
    observer.send_raw.reset_mock()
    bodies = [build_player_props({PLPROP.GANI: "walk", PLPROP.SPRITE: 3, PLPROP.X2: 61.0, PLPROP.Y2: 30.0}),
              build_player_props({PLPROP.SPRITE: 3, PLPROP.X2: 0.5, PLPROP.Y2: 30.0, PLPROP.GMAPLEVELX: 1}),
              build_player_props({PLPROP.CURCHAT: "hi there", PLPROP.NICKNAME: "Walker"})]
    run(walker._dispatch_packet(PLI.PLAYERPROPS, bodies[0][1:-1]))
    run(walker._dispatch_packet(PLI.PLAYERPROPS, bodies[1][1:-1]))
    run(walker._dispatch_packet(PLI.ENTERLEVEL, b"!"))
    run(walker._dispatch_packet(PLI.PLAYERPROPS, bodies[2][1:-1]))
    return stream(observer), stream(walker)


def test_2d_bytes_are_identical_with_crosssee_on_off_and_no_3d(tmp_path, derived):
    roots = [tmp_path / n for n in ("plain", "off", "on", "on_linked")]
    results = []
    for i, root in enumerate(roots):
        write_world(root)
        if i == 0:
            server = make_server(root)
        else:
            server = Rig(root, derived, crosssee=i >= 2).server
        # a player elsewhere on the map, standing still; linked to the 3D world in the last case
        p = Player(server, 9, AsyncMock(), MagicMock())
        p.send_raw = AsyncMock()
        p.logged_in = p.level_loaded = True
        p.account_name = p.nickname = "far3d"
        p.connection_type = PLTYPE.CLIENT3
        server.players[9] = p
        run(p.warp("c3.nw", 30.0, 30.0))
        if i == 3:
            rig_world = server.world3d
            rig_world.remember_login(p, "pw")
            rig_world.attach(p, oob.ConnectRequest(1, (0, 0, 0, 0), oob.GAME_STRING, 24, 24, "pw", ("far3d", "")),
                             ("127.0.0.1", 40009), 1000.0)
            run(rig_world.service(1000.05, 1000))
        results.append(two_d_session(server, observer_id=3))
        if i == 3:
            run(rig_world.service(1000.1, 1000))
    assert results[1] == results[0]
    assert results[2] == results[0]
    assert results[3] == results[0]


# -- 2D to 3D: proxies -------------------------------------------------------------------------------


def test_a_2d_player_is_a_proxy_with_nickname_chat_heading_and_follows_its_moves(rig):
    viewer = rig.player(2, "viewer3d", x=20.0, y=20.0, link=True)
    bob = rig.player(3, "bob", x=30.0, y=30.0)
    rig.settle()
    st = rig.seen(viewer, ("proxy", 3))
    assert st is not None and st.name == "Player_bob" and st.nickname == "bob"
    x, y = point(rig, 30.0, 30.0)
    assert (st.position[0], st.position[1]) == (x, y) == (30 + FOOT_X - 64, 64 - (30 + FOOT_Y))
    assert st.position[2] == pytest.approx(rig.bridge.ground(x, y))
    # A move, a turn and a chat line through the prop handler reach the proxy.
    run(bob._dispatch_packet(PLI.PLAYERPROPS, client_props_body(
        {PLPROP.SPRITE: 3, PLPROP.X2: 33.5, PLPROP.Y2: 30.0, PLPROP.CURCHAT: "hello 3d"})))
    rig.tick()
    rig.tick()
    st = rig.seen(viewer, ("proxy", 3))
    assert (st.position[0], st.position[1]) == point(rig, 33.5, 30.0)
    assert st.chat == "hello 3d"
    assert st.angle == pytest.approx(1.5707963, abs=1e-5)        # facing east: +90 degrees


def test_proxies_leave_for_an_interior_and_on_logout_and_come_back(rig):
    viewer = rig.player(2, "viewer3d", link=True)
    bob = rig.player(3, "bob")
    rig.settle()
    assert rig.seen(viewer, ("proxy", 3)) is not None
    run(bob.warp("a.nw", 30.0, 30.0))            # not a gmap segment
    rig.settle()
    assert rig.seen(viewer, ("proxy", 3)) is None and 3 not in rig.world.proxies
    run(bob.warp("c2.nw", 10.0, 10.0))
    rig.settle()
    st = rig.seen(viewer, ("proxy", 3))
    assert st is not None and (st.position[0], st.position[1]) == point(rig, 10.0, 10.0, (0, 1))
    rig.world.player_left(bob)
    del rig.server.players[3]
    rig.tick()
    assert rig.seen(viewer, ("proxy", 3)) is None


def test_a_player_outside_the_window_is_not_shown(tmp_path, derived):
    write_world(tmp_path)
    rig = Rig(tmp_path, derived, window="0,0,1,1")
    viewer = rig.player(2, "viewer3d", link=True)
    rig.player(3, "inside", level="c0.nw")
    rig.player(4, "outside", level="c1.nw")
    rig.settle()
    assert rig.seen(viewer, ("proxy", 3)) is not None
    assert rig.seen(viewer, ("proxy", 4)) is None


def test_a_linked_player_has_no_proxy_and_proxies_are_capped(tmp_path, derived):
    write_world(tmp_path)
    rig = Rig(tmp_path, derived)
    a = rig.player(2, "a3d", link=True)
    b = rig.player(3, "b3d", x=40.0, link=True)
    rig.settle()
    assert rig.world.proxies == {}
    assert rig.seen(a, ("player", 3)) is not None              # the linked relay shows b
    rig.bridge.max_proxies = 1
    rig.player(4, "c2d")
    rig.player(5, "d2d")
    rig.settle()
    assert len(rig.world.proxies) == 1 and rig.bridge.stats.proxies_capped >= 1


def test_hostile_2d_text_and_positions_do_not_reach_the_scene_raw(rig):
    viewer = rig.player(2, "viewer3d", link=True)
    bob = rig.player(3, "bob")
    bob.chat = "a\x00b\x1bc" + "x" * 500
    bob.nickname = "\x07evil\nnick"
    rig.settle()
    st = rig.seen(viewer, ("proxy", 3))
    assert all(32 <= ord(ch) < 256 and ord(ch) != 127 for ch in st.chat + st.nickname)
    assert len(st.chat) <= 200 and len(st.nickname) <= 32
    for bad in (float("nan"), float("inf"), 1e12, -5e5):
        bob.x = bad
        rig.settle(0.6)
        assert rig.seen(viewer, ("proxy", 3)) is None, bad
    bob.x = 30.0
    rig.settle()
    assert rig.seen(viewer, ("proxy", 3)) is not None


# -- 3D to 2D: the same prop path --------------------------------------------------------------------


def test_coordinates_agree_both_ways(rig):
    """A 2D player on a tile and a 3D player sent to the mapped point stand on the same spot."""
    rig.player(2, "viewer3d", x=20.0, y=20.0, link=True)
    bob = rig.player(3, "bob", level="c0.nw", x=24.0, y=26.5)
    alice = rig.player(4, "alice3d", level="c0.nw", x=20.0, y=26.5, link=True)
    rig.settle()
    target = point(rig, 24.0, 26.5)
    rig.walk(alice, *target)
    rig.settle()
    assert (alice.level, alice.x, alice.y) == (bob.level, bob.x, bob.y)
    # and the other way: what bob's 3D viewer is shown for alice is where alice's own link is.
    viewer = rig.server.players[2]
    st = rig.seen(viewer, ("player", 4))
    assert (st.position[0], st.position[1]) == pytest.approx(target)
    assert (st.position[0], st.position[1]) == pytest.approx(
        (rig.seen(viewer, ("proxy", 3)).position[0], rig.seen(viewer, ("proxy", 3)).position[1]))


def test_3d_moves_reach_2d_clients_as_player_props_with_direction_and_gani(rig):
    watcher = rig.player(3, "watcher", x=30.0, y=40.0)
    alice = rig.player(4, "alice3d", x=20.0, y=30.0, link=True)
    rig.settle()
    watcher.send_raw.reset_mock()
    start = rig.world.sessions[4].position
    rig.walk(alice, start[0] + 4.0, start[1], angle=1.5707963)       # east
    packets = [p for p in split(stream(watcher)) if p[0] == PLO.OTHERPLPROPS]
    assert packets
    seen = {}
    for _, body in packets:
        r = PacketReader(body)
        assert r.read_gshort() == 4
        seen.update(props_of(body[2:]))
    assert seen.get(PLPROP.SPRITE) == 3 and seen.get(PLPROP.GANI) == "walk"
    assert alice.x == pytest.approx(24.0) and alice.direction == 3
    rig.settle(0.6)
    assert alice.gani == "idle"


def test_presence_bodies_carry_only_move_turn_and_chat(rig, monkeypatch):
    alice = rig.player(4, "alice3d", link=True)
    rig.settle()
    bodies = []
    orig = alice._handle_player_props

    async def spy(data, **kw):
        bodies.append(props_of(data))
        await orig(data, **kw)
    monkeypatch.setattr(alice, "_handle_player_props", spy)
    s = rig.world.sessions[4]
    rig.walk(alice, s.position[0] + 2, s.position[1] + 1, chat="hi", nick="HACKED")
    rig.settle()
    allowed = {PLPROP.GANI, PLPROP.CURCHAT, PLPROP.SPRITE, PLPROP.X2, PLPROP.Y2,
               PLPROP.GMAPLEVELX, PLPROP.GMAPLEVELY}
    assert bodies and all(set(b) <= allowed for b in bodies)
    assert alice.nickname == "alice3d"
    # a TCP packet of the presence for combat or items is dropped
    alice._handlers[PLI.BOMBADD] = AsyncMock()
    run(alice._dispatch_packet(PLI.BOMBADD, b"  "))
    alice._handlers[PLI.BOMBADD].assert_not_awaited()


def test_a_seam_crossing_is_byte_for_byte_a_2d_walkers(tmp_path, derived):
    """The 3D player walks c0 -> c1; the bodies the bridge applied are then replayed by a 2D walker on a
    fresh server with the same layout: the observer receives the same bytes, with one level change."""
    write_world(tmp_path / "a")
    rig = Rig(tmp_path / "a", derived)
    observer = rig.player(3, "observer", level="c1.nw", x=5.0, y=30.0)
    walker = rig.player(2, "walker", level="c0.nw", x=58.0, y=30.0, link=True)
    rig.settle()
    applied = []
    orig = walker._handle_player_props

    async def spy(data, **kw):
        applied.append(("props", data))
        await orig(data, **kw)
    orig_enter = walker._handle_enter_level

    async def spy_enter(data):
        applied.append(("enter", data))
        await orig_enter(data)
    walker._handle_player_props = spy
    walker._handle_enter_level = spy_enter
    observer.send_raw.reset_mock()
    s = rig.world.sessions[2]
    rig.walk(walker, s.position[0] + 8.0, s.position[1], angle=1.5707963)
    rig.settle(0.6)
    got_3d = stream(observer)
    assert walker.level.name == "c1.nw"
    assert [k for k, _ in applied].count("enter") == 1
    hop = [props_of(d) for k, d in applied if k == "props" and PLPROP.GMAPLEVELX in props_of(d)]
    assert len(hop) == 1 and hop[0][PLPROP.GMAPLEVELX] == 1 and 0 <= hop[0][PLPROP.X2] < 64

    # The same walk by a 2D client: the bodies a 2D client would send, through PLI packets.
    write_world(tmp_path / "b")
    server = make_server(tmp_path / "b")
    obs2 = Player(server, 3, AsyncMock(), MagicMock())
    w2 = Player(server, 2, AsyncMock(), MagicMock())
    for p, name in ((obs2, "observer"), (w2, "walker")):
        p.send_raw = AsyncMock()
        p.logged_in = p.level_loaded = True
        p.account_name = p.nickname = name
        p.connection_type = PLTYPE.CLIENT3
        server.players[p.id] = p
    run(obs2.warp("c1.nw", 5.0, 30.0))
    run(w2.warp("c0.nw", 58.0, 30.0))
    obs2.send_raw.reset_mock()
    # (the 3D walk began with the link adopting the walker's 2D spot, which sends nothing)
    for kind, data in applied:
        run(w2._dispatch_packet(PLI.PLAYERPROPS if kind == "props" else PLI.ENTERLEVEL, data))
    assert stream(obs2) == got_3d
    assert w2.level.name == "c1.nw" and (w2.x, w2.y) == (walker.x, walker.y)


def test_chat_goes_both_ways_once(rig):
    viewer = rig.player(2, "alice3d", x=20.0, y=30.0, link=True)
    bob = rig.player(3, "bob", x=24.0, y=30.0)
    rig.settle()
    bob.send_raw.reset_mock()
    s = rig.world.sessions[2]
    rig.move(viewer, s.position[0], s.position[1], chat="hello 2d")
    rig.tick()
    chats = [p for p in split(stream(bob)) if p[0] == PLO.OTHERPLPROPS
             and props_of(p[1][2:]).get(PLPROP.CURCHAT) == "hello 2d"]
    assert len(chats) == 1 and viewer.chat == "hello 2d"
    v = s.version
    rig.tick()
    assert s.version == v                     # the TCP state brings nothing new back
    run(bob._dispatch_packet(PLI.PLAYERPROPS, client_props_body({PLPROP.CURCHAT: "hi 3d"})))
    rig.tick()
    rig.tick()
    assert rig.seen(viewer, ("proxy", 3)).chat == "hi 3d"
    # a muted 3D player's line does not reach 2D
    viewer.is_muted = True
    bob.send_raw.reset_mock()
    rig.move(viewer, s.position[0], s.position[1], chat="muted line")
    rig.tick()
    assert viewer.chat == "hello 2d" and b"muted line" not in stream(bob)


def test_an_interior_keeps_3d_moves_3d_only_and_the_return_adopts_the_2d_spot(rig):
    alice = rig.player(4, "alice3d", link=True)
    rig.settle()
    run(alice.warp("a.nw", 12.0, 12.0))
    s = rig.world.sessions[4]
    rig.walk(alice, s.position[0] + 3, s.position[1])
    assert (alice.level.name, alice.x, alice.y) == ("a.nw", 12.0, 12.0)
    run(alice.warp("c3.nw", 10.0, 20.0))
    rig.settle()
    assert (s.position[0], s.position[1]) == point(rig, 10.0, 20.0, (1, 1))


def test_direction_hysteresis():
    assert direction_for_heading(0.0, 2) == 0
    assert direction_for_heading(60.0, 0) == 0           # 60 degrees off north: within 45 + 20
    assert direction_for_heading(70.0, 0) == 3
    assert direction_for_heading(300.0, 0) == 0
    assert direction_for_heading(290.0, 0) == 1
    assert direction_for_heading(200.0, 3) == 2
    assert direction_for_heading(270.0, 2) == 1
    assert direction_for_heading(None, 1) == 1


# -- collision ---------------------------------------------------------------------------------------


def paint(rig, name, xs, ys, tile):
    level = rig.server.world.get_level(name)
    for y in ys:
        for x in xs:
            level.set_tile(x, y, tile)


def box_hits_wall(rig, player):
    level = player.level
    x0, y0 = player.x + 0.5, player.y + 1.0
    return any(tiletypes.TILE_TYPES[level.get_tile(tx, ty)] >= 20
               for ty in range(int(y0), int(y0 + 2 - 1e-9) + 1)
               for tx in range(int(x0), int(x0 + 2 - 1e-9) + 1))


def test_a_wall_stops_the_3d_player_and_it_is_told_where(rig):
    paint(rig, "c0.nw", [40], range(64), WALL)
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    clamped = rig.world.stats.moves_clamped
    rig.walk(alice, s.position[0] + 15, s.position[1])
    rig.settle()
    assert rig.bridge.stats.moves_blocked >= 1 and rig.world.stats.moves_clamped > clamped
    assert alice.x + 2.5 <= 40.0 + 1e-9 and not box_hits_wall(rig, alice)
    assert s.link.player.position == s.position          # the correction went to the client


def test_one_big_step_does_not_tunnel_through_a_one_tile_wall(rig):
    paint(rig, "c0.nw", [40], range(64), WALL)
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    rig.move(alice, s.position[0] + 30, s.position[1])         # 30 m in one update
    rig.settle()
    assert alice.level.name == "c0.nw" and alice.x < 40 and not box_hits_wall(rig, alice)


def test_water_does_not_block_and_the_map_edge_does(rig):
    paint(rig, "c0.nw", range(34, 40), range(64), WATER)
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    rig.walk(alice, s.position[0] + 8, s.position[1])
    assert alice.x == pytest.approx(38.0)
    rig.walk(alice, s.position[0], s.position[1] + 40)           # north, off the map's top edge
    rig.settle()
    assert alice.y + 1.0 >= 0 and not box_hits_wall(rig, alice)     # the box stays on the map


# -- presence rules ----------------------------------------------------------------------------------


def test_a_presence_takes_no_damage_and_gets_no_knock_back(rig):
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    bob = rig.player(3, "bob", x=31.0, y=30.0)
    hearts = alice.hearts
    rig.settle()
    assert alice.presence_3d is PRESENCE_RULES       # adopted on the map
    alice.send_raw.reset_mock()
    from pygserver.protocol.packets import PacketBuilder
    body = PacketBuilder().write_gshort(4).write_gchar(64).write_gchar(64).write_gchar(2).build()
    run(bob._dispatch_packet(PLI.HURTPLAYER, body))
    run(rig.server.combat_manager.apply_damage(alice, 4, 64, 64))
    assert alice.hearts == hearts
    assert all(pid != PLO.HURTPLAYER for pid, _ in split(stream(alice)))


def test_a_presence_is_not_hunted_and_triggers_no_npc_events(rig, monkeypatch):
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()                                      # the presence starts on adoption
    level = rig.server.world.get_level("c0.nw")
    baddy = run(rig.server.baddy_manager.add_baddy(level, 32.0, 30.0, BaddyType(0)))
    baddy.mode = BDMODE.HUNT
    run(rig.server.baddy_manager._update_baddy_ai(baddy, level, 0.1))
    assert baddy.target_player_id is None
    fired = []
    monkeypatch.setattr(rig.server.npc_manager, "_fire_gs1", lambda npc, ev, p, *a, **k: fired.append(ev))
    monkeypatch.setattr(rig.server.npc_manager, "get_npcs_on_level", lambda lv: [MagicMock()])
    run(rig.server.npc_manager.on_player_enters(alice, level))
    run(rig.server.npc_manager.on_player_leaves(alice, level))
    assert fired == []
    touched = AsyncMock()
    monkeypatch.setattr(rig.server.npc_manager, "check_touches", touched)
    rig.settle()
    s = rig.world.sessions[4]
    rig.walk(alice, s.position[0] + 2, s.position[1])
    touched.assert_not_awaited()


def test_a_presence_does_not_take_level_links(rig, monkeypatch):
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    import pygserver.handlers.movement as movement
    called = AsyncMock(return_value=True)
    monkeypatch.setattr(movement, "run_touches", called)
    monkeypatch.setattr(movement, "touches_for_props", lambda p, props: [object()])
    rig.settle()
    s = rig.world.sessions[4]
    rig.walk(alice, s.position[0] + 2, s.position[1])
    called.assert_not_awaited()
    assert alice.level.name == "c0.nw"


def test_unlinking_ends_the_presence_and_the_player_becomes_a_proxy(rig):
    viewer = rig.player(2, "viewer3d", link=True)
    alice = rig.player(4, "alice3d", x=40.0, link=True)
    rig.settle()
    assert alice.presence_3d is PRESENCE_RULES and 4 not in rig.world.proxies
    rig.world.detach(rig.world.sessions[4], "closed")
    rig.settle()
    assert alice.presence_3d is None
    assert rig.seen(viewer, ("proxy", 4)) is not None


# -- through a real 3D client ------------------------------------------------------------------------


async def test_a_real_link3d_client_sees_the_2d_player_move(tmp_path, derived):
    from reborn_protocol.link3d import Link3D
    from pygserver.world3d.udp import Endpoint3D
    from reborn_protocol.link3d.server_handshake import challenge_digest, time_bucket  # noqa: F401
    write_world(tmp_path)
    rig = Rig(tmp_path, derived)
    ep = Endpoint3D(rig.world, clock=rig.clock, secret=b"k" * 32)

    class Tr:
        sent = []

        def sendto(self, data, addr):
            self.sent.append((bytes(data), addr))

        def close(self):
            pass
    tr = Tr()
    ep.connection_made(tr)
    alice = Player(rig.server, 2, AsyncMock(), MagicMock())
    alice.send_raw = AsyncMock()
    alice.logged_in = alice.level_loaded = True
    alice.account_name = alice.nickname = "alice"
    alice.connection_type = PLTYPE.CLIENT3
    alice.session.writer = MagicMock()
    alice.session.writer.get_extra_info = lambda key: ("127.0.0.1", 50002)
    rig.server.players[2] = alice
    await alice.warp("c0.nw", 20.0, 30.0)
    rig.world.remember_login(alice, "pw")
    bob = Player(rig.server, 3, AsyncMock(), MagicMock())
    bob.send_raw = AsyncMock()
    bob.logged_in = bob.level_loaded = True
    bob.account_name = bob.nickname = "bob"
    bob.connection_type = PLTYPE.CLIENT3
    rig.server.players[3] = bob
    await bob.warp("c0.nw", 25.0, 30.0)
    c = Link3D("alice", password="pw")
    c.start(rig.clock.t)
    addr = ("127.0.0.1", 40002)

    async def step():
        rig.clock.t = round(rig.clock.t + 0.05, 6)
        now = rig.clock.t
        for d in c.poll(now):
            ep.receive(d, addr, now)
        await ep.tick(now)
        out, tr.sent[:] = list(tr.sent), []
        for data, a in out:
            if a == addr:
                c.datagram_received(data, now)
        c.drain_events()

    def bob_ghost():
        return next((g.state for _, g in c.ghosts.items()
                     if g.class_name == "GameObject" and g.state.name == "Player_bob"), None)
    for _ in range(600):
        await step()
        if bob_ghost() is not None:
            break
    st = bob_ghost()
    assert st is not None and st.nickname == "bob"
    await bob._dispatch_packet(PLI.PLAYERPROPS, client_props_body({PLPROP.X2: 27.0, PLPROP.Y2: 30.0}))
    for _ in range(40):
        await step()
    assert (bob_ghost().position[0], bob_ghost().position[1]) == pytest.approx(
        rig.bridge.point_for(27.0, 30.0, (0, 0)))


# -- review fixes: presence only while the bridge drives the body ------------------------------------


def npc_spy(rig, monkeypatch):
    fired = []
    monkeypatch.setattr(rig.server.npc_manager, "_fire_gs1", lambda npc, ev, p, *a, **k: fired.append(ev))
    monkeypatch.setattr(rig.server.npc_manager, "get_npcs_on_level",
                        lambda lv: [MagicMock(trigger_event=AsyncMock())])
    return fired


def test_linked_on_an_interior_is_an_ordinary_2d_player(rig, monkeypatch):
    eve = rig.player(5, "eve", level="a.nw", x=30.0, y=30.0, link=True)
    rig.settle()
    assert eve.presence_3d is None
    hearts = eve.hearts
    run(rig.server.combat_manager.apply_damage(eve, 2, 64, 64))
    assert eve.hearts < hearts
    fired = npc_spy(rig, monkeypatch)
    run(rig.server.npc_manager.on_player_enters(eve, eve.level))
    assert fired == ["playerenters"]
    run(eve._dispatch_packet(PLI.PLAYERPROPS, client_props_body({PLPROP.X2: 10.0, PLPROP.Y2: 12.0})))
    rig.settle()
    assert (eve.level.name, eve.x, eve.y) == ("a.nw", 10.0, 12.0)


def test_walking_from_an_interior_to_the_map_and_back_toggles_the_presence(rig):
    alice = rig.player(4, "alice3d", level="a.nw", link=True)
    rig.settle()
    assert alice.presence_3d is None
    run(alice.warp("c0.nw", 30.0, 30.0))
    rig.settle()
    assert alice.presence_3d is PRESENCE_RULES
    run(alice.warp("a.nw", 30.0, 30.0))
    rig.tick()
    assert alice.presence_3d is None
    run(alice.warp("c1.nw", 20.0, 20.0))
    rig.settle()
    assert alice.presence_3d is PRESENCE_RULES
    rig.world.detach(rig.world.sessions[4], "closed")
    assert alice.presence_3d is None


def test_its_own_tcp_client_cannot_move_a_presence(rig):
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    before = (alice.level, alice.x, alice.y, alice.direction, alice.gani)
    run(alice._dispatch_packet(PLI.PLAYERPROPS, client_props_body(
        {PLPROP.GANI: "sword", PLPROP.SPRITE: 1, PLPROP.X2: 5.0, PLPROP.Y2: 5.0, PLPROP.GMAPLEVELX: 1,
         PLPROP.CURCHAT: "tcp chat still works"})))
    assert (alice.level, alice.x, alice.y, alice.direction, alice.gani) == before
    assert alice.chat == "tcp chat still works"
    rig.settle()
    assert (alice.level, alice.x, alice.y) == before[:3]


def test_a_server_warp_inside_the_window_is_adopted_by_the_3d_player(rig):
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    run(alice.warp("c3.nw", 10.0, 10.0))
    rig.tick()
    rig.tick()
    rig.settle()
    assert (alice.level.name, alice.x, alice.y) == ("c3.nw", 10.0, 10.0)
    want = point(rig, 10.0, 10.0, (1, 1))
    assert (s.position[0], s.position[1]) == want
    assert tuple(s.link.player.position[:2]) == want          # the client was corrected
    assert alice.presence_3d is PRESENCE_RULES


def test_a_server_warp_out_of_the_window_ends_the_presence(tmp_path, derived):
    write_world(tmp_path)
    rig = Rig(tmp_path, derived, window="0,0,1,1")
    alice = rig.player(4, "alice3d", level="c0.nw", link=True)
    rig.settle()
    assert alice.presence_3d is PRESENCE_RULES
    run(alice.warp("c1.nw", 12.0, 12.0))
    rig.settle()
    assert alice.presence_3d is None and (alice.level.name, alice.x, alice.y) == ("c1.nw", 12.0, 12.0)


def test_the_docstring_table_lists_exactly_the_refused_packets(rig):
    import re
    doc = bridge_mod.__doc__
    listed = set(re.findall(r"PLI_([A-Z0-9]+)", doc.split("refused packets:", 1)[1].split("\n\n", 1)[0]))
    assert {getattr(PLI, n) for n in listed} == set(PRESENCE_RULES.refused_packets)
    for wanted in (PLI.ITEMADD, PLI.ITEMDEL, PLI.BOARDMODIFY):
        assert wanted in PRESENCE_RULES.refused_packets
    assert PLI.TRIGGERACTION not in PRESENCE_RULES.refused_packets       # the 3D scripts' triggers
    alice = rig.player(4, "alice3d", link=True)
    bob = rig.player(3, "bob")
    rig.settle()
    for pid in PRESENCE_RULES.refused_packets:
        for p, reached in ((alice, False), (bob, True)):
            spy = AsyncMock()
            p._handlers[pid] = spy
            run(p._dispatch_packet(pid, b"  "))
            assert spy.await_count == (1 if reached else 0), (pid, p.account_name)


def test_npc_leave_pairs_with_the_enter_whatever_the_presence_is_at_leave(rig, monkeypatch):
    bob = rig.player(3, "bob", level="a.nw")
    fired = npc_spy(rig, monkeypatch)
    level = bob.level
    run(rig.server.npc_manager.on_player_enters(bob, level))
    bob.presence_3d = PRESENCE_RULES
    run(rig.server.npc_manager.on_player_leaves(bob, level))
    assert fired == ["playerenters", "playerleaves"]
    fired.clear()
    run(rig.server.npc_manager.on_player_enters(bob, level))         # entered as a presence
    bob.presence_3d = None
    run(rig.server.npc_manager.on_player_leaves(bob, level))
    assert fired == []


# -- review fixes 2: the presence ends at the level change itself -------------------------------------


def event_log(rig, monkeypatch):
    log = []
    monkeypatch.setattr(rig.server.npc_manager, "_fire_gs1",
                        lambda npc, ev, p, *a, **k: log.append((ev, p.level.name if p.level else None)))
    monkeypatch.setattr(rig.server.npc_manager, "get_npcs_on_level",
                        lambda lv: [MagicMock(trigger_event=AsyncMock())])
    return log


def warp_body(x, y, name):
    return bytes([32 + int(x * 2), 32 + int(y * 2)]) + name.encode()


def test_a_presence_warped_into_an_interior_is_an_ordinary_player_at_once(rig, monkeypatch):
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    assert alice.presence_3d is PRESENCE_RULES
    log = event_log(rig, monkeypatch)
    run(alice.warp("a.nw", 30.0, 30.0))                  # a server or script warp, no 3D tick yet
    assert alice.presence_3d is None
    assert ("playerenters", "a.nw") in log
    hearts = alice.hearts
    run(rig.server.combat_manager.apply_damage(alice, 2, 64, 64))
    assert alice.hearts < hearts
    log.clear()
    run(alice.warp("b.nw" if rig.server.world.get_level("b.nw") else "c1.nw", 20.0, 20.0))
    assert log and log[0][0] == "playerleaves"


def test_the_seam_hop_keeps_the_presence(rig):
    alice = rig.player(4, "alice3d", level="c0.nw", x=58.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    for _ in range(40):
        rig.move(alice, s.position[0] + 0.25, s.position[1])
        rig.tick()
        assert alice.presence_3d is PRESENCE_RULES, alice.level.name
    assert alice.level.name == "c1.nw"


def test_a_linked_player_entering_the_map_is_ordinary_until_adopted(rig, monkeypatch):
    bob = rig.player(4, "bob3d", level="a.nw", link=True)
    rig.settle()
    log = event_log(rig, monkeypatch)
    run(bob.warp("c0.nw", 30.0, 30.0))
    assert bob.presence_3d is None and ("playerenters", "c0.nw") in log
    hearts = bob.hearts
    run(rig.server.combat_manager.apply_damage(bob, 2, 64, 64))
    assert bob.hearts < hearts
    rig.settle()
    assert bob.presence_3d is PRESENCE_RULES
    log.clear()
    run(bob.warp("a.nw", 30.0, 30.0))                    # leaving c0, entered as an ordinary player
    assert log[0] == ("playerleaves", "a.nw") or log[0][0] == "playerleaves"
    assert bob.presence_3d is None


def test_a_presences_own_warp_inside_the_window_is_refused(rig):
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    where = (alice.level, alice.x, alice.y, s.position)
    alice.send_raw.reset_mock()
    run(alice._dispatch_packet(PLI.LEVELWARP, warp_body(5.0, 25.0, "c3.nw")))
    from pygserver.protocol.packets import PacketBuilder
    run(alice._dispatch_packet(PLI.LEVELWARPMOD, PacketBuilder().write_gint5(0).build()
                               + warp_body(5.0, 25.0, "c1.nw")))
    rig.settle()
    assert (alice.level, alice.x, alice.y, s.position) == where
    assert [pid for pid, _ in split(stream(alice))].count(PLO.WARPFAILED) == 2


def test_client_side_npc_packets_are_refused_for_a_presence():
    for pid in (PLI.NPCPROPS, PLI.NPCDEL, PLI.PUTNPC):
        assert pid in PRESENCE_RULES.refused_packets
