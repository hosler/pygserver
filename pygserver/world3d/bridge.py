"""Cross-play between 2D and 3D clients on a 3D world derived from the 2D gmap (``world3dcrosssee``).

pygserver's own extension ("one world, two views", stages 3 and 4; the reference server has no 3D
side). Only built when ``enable3d``, ``world3dcrosssee`` and ``world3dsource = gmap:<name>`` are all
on: with any of them off this module is never imported and nothing on the 2D wire changes.

Coordinates go through :mod:`.tilemap` (the frozen contract). A 2D player's 3D point is its
standing point, the sprite origin plus (:data:`FOOT_X`, :data:`FOOT_Y`) = (1.5, 2.0) tiles: the
point every ground test of the reference client samples (Preagonal/FourPlay/quattroplay/src/
TInitStatics.cpp:1277-1278, transcribed as pyReborn's ``PLAYER_GROUND_X/Y``) and the centre of
the 2D collision box (``collision.player_collision_rect``). Both directions use it, so a 2D player
on a tile and a 3D player at the mapped point stand on the same spot.

2D to 3D. Every logged-in game client on a segment of the gmap inside the window, without a 3D link
of its own, is a *proxy*: a GameObject ``Player_<account>`` at its standing point (ground height of
the derived terrain), heading from its 2D direction, the world's player shape, nickname and chat
cleaned by ``clean_text`` as the linked players' are. Proxies go through the world's one relay
(:meth:`World3D._relay`: interest radius, per-recipient refresh, nearest-K), keyed ``("proxy", id)``.
The prop handler (``handlers/movement.py``) marks a player changed; changes reach the proxies on
the next 3D tick, and a sweep every :data:`PROXY_RECONCILE_S` catches what no prop packet carries
(server warps, script moves, logins). A player who leaves the window or the gmap (an interior)
loses its proxy and gets it back on return; logout drops it. At most ``max_players`` proxies.

3D to 2D. A linked player already owns a TCP ``Player``. While it stands on a window segment of the
gmap, each accepted 3D move becomes the PLI_PLAYERPROPS body a 2D client would send for that walk
(SPRITE with the direction, X2/Y2 in the segment's frame, GMAPLEVELX/Y on a seam crossing, GANI
walk/idle by speed, CURCHAT for a chat line), handed to ``Player._handle_player_props``, the
handler a 2D client's packet reaches; a crossing is followed by the client's PLI_ENTERLEVEL
(``_handle_enter_level``), as the reference client sends it after entering a level. So the other
2D clients get exactly the packets a 2D walker produces, view changes and segment crossings
included. At most one body per :data:`PRESENCE_SEND_INTERVAL_S` (a 2D client sends at most one
position packet per 50 ms tick). The direction is the quadrant nearest the 3D heading, kept until
the heading is :data:`DIRECTION_HYSTERESIS_DEG` past the quadrant's edge. Only those props are ever
built: a 3D client can move, turn and chat, nothing else (nickname, look, gear and the rest stay
the account's). When the TCP player is off the gmap (an interior), 3D moves stay 3D only; when it
comes back, the 3D player is moved to its 2D spot.

Who moves the body. While the bridge drives it, the bridge is its only mover: the position,
direction and animation props (:attr:`PresenceRules.bridge_props`) in a PLI_PLAYERPROPS from the
player's own TCP client are dropped (the rest of that packet, chat, nickname and so on, applies).
The presence ends the moment the body's level changes to one off the window or the gmap
(``LevelTransitions._level_changed_3d`` calls :meth:`Bridge.level_changed` before any enter event),
and starts only when a tick adopts the body on the map, so the enter and damage of the level it
arrives on are those of an ordinary player. Its own client may not warp it within the window
(the reply is PLO_WARPFAILED, as for any refused client warp); a warp out of the window is allowed.
The server can still move it (a staff warp, a script's ``setlevel2``, a jail): the bridge keeps the
(level, x, y) it applied last, and a body found elsewhere was moved by the server. Inside the
window the bridge adopts that spot (the 3D player is corrected there with the message the speed
clamp sends, and reports written before the client saw it are refused: ``World3D.hold_move``); off the
window or the gmap the presence ends.

Collision. After the speed and box clamp, :meth:`Bridge.collide` walks the step's x part, then its
y part (an axis-separated slide), each in :data:`COLLISION_STEP_M` samples (finer than a tile, so a
one-tile wall cannot be skipped), and stops a part flush against the first sample whose 2D collision
box (32 x 32 px at the sprite origin + (8, 16),
``Player::getCollisionBoundingBox``) touches a blocking tile, read through
``collision.TileProbe`` (``Level::getTileTypeAt``: off the map or a missing segment is BLOCKING).
Blocking is the reference client's walk rule, types >= 20 and type 4 (pyReborn
``tiletypes.type_is_blocking``, TServerLevel.cpp:742). Water (11) and lava (12) do not block: 2D
players swim there. A box that already touches blocking tiles (a spawn, a server or script move against a
wall) never follows the client's step: the server puts it at the nearest free spot (:meth:`Bridge.free_spot`)
or, with none within reach, keeps it where it is. The correction goes back to the client as the speed
clamp's does.

Presence rules. A linked player is a presence only while the bridge drives its body: from the
tick that adopts it on a window segment of the gmap until it leaves the window or the gmap, or the
link goes (a linked player in an interior is an ordinary 2D player). :data:`PRESENCE_RULES`, every
flag a named field:

=============================== ============ =====================================================
2D participation                 3D presence  where
=============================== ============ =====================================================
damage, knock-back, death        no           ``combat.apply_damage`` returns (no PLO_HURTPLAYER)
hit by arrows / thrown objects   no           arrow and throw loops skip it (``combat.py``)
baddy targeting                  no           ``baddy.py`` nearest-player scan skips it
NPC touch, gani, chat events     no           ``handlers/movement.py`` (``npc_events``)
NPC enter / leave events         no           ``npc.on_player_enters/leaves``
level links and signs            no           ``handlers/movement.py`` (``links_and_signs``)
own combat, items, chests,       no           ``Player._dispatch_packet`` drops ``refused_packets``
items laid or deleted, tiles,                 (the list below)
baddy edits, horses, PK claims
own TCP moves, turns, ganis      no           ``handlers/movement.py`` drops ``bridge_props``
own warps into the window        no           PLO_WARPFAILED, as for any refused client warp
                                              (``handlers/movement.py``); a warp out of the window
                                              is allowed and ends the presence
client-side NPC edits            no           refused packets (``serverside = false`` only)
trigger actions (PLI_TRIGGER-    yes          the 3D client's weapon scripts send them over TCP
ACTION)                                       (pyReborn ``pyreborn3d/scripts/host3d.py``
                                              ``_uplink``), e.g. the GUI example's triggerserver
level leader (baddy sync)        n/a          gmap segments have no leader; PLI_BADDYPROPS refused
seen by 2D clients and scripts   yes          the normal player relay; GS1 ``players`` lists it
chat seen by 2D clients          yes          CURCHAT through the prop handler
=============================== ============ =====================================================

The refused packets: PLI_BOMBADD, PLI_BOMBDEL, PLI_HORSEADD, PLI_HORSEDEL, PLI_ARROWADD,
PLI_FIRESPY, PLI_THROWCARRIED, PLI_ITEMADD, PLI_ITEMDEL, PLI_CLAIMPKER, PLI_BADDYPROPS,
PLI_BADDYHURT, PLI_BADDYADD, PLI_OPENCHEST, PLI_HURTPLAYER, PLI_EXPLOSION, PLI_ITEMTAKE,
PLI_HITOBJECTS, PLI_SHOOT, PLI_SHOOT2, PLI_BOARDMODIFY, PLI_NPCPROPS, PLI_NPCDEL, PLI_PUTNPC (the
last three act only with ``serverside = false``).

NPC enter and leave events stay paired: a leave fires exactly when the enter for that level fired
(``npc.on_player_enters`` records a suppressed entry), whatever the presence is at leave time.

A 2D player cannot reach a 3D player through this: hits are dropped before any packet and nothing a
2D client sends moves another player. Text into the 3D scene is cleaned by
``clean_text``; positions are checked finite and inside the terrain before a proxy exists.

Not covered: level sources (``level:<name>``: no gmap, cross-play stays off), the 2D view of a 3D
player's height or jumps, and NPC scripts that walk their own ``players`` list.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, Optional, Set, Tuple

from reborn_protocol import coords
from reborn_protocol.link3d.scene import FLAG_PLAYER, SceneObject, clean_text

from ..attachments import absolute_position
from ..collision import TileProbe
from ..protocol.constants import PLI, PLPROP, PLTYPE
from ..protocol.packets import build_player_props
from . import tilemap
from .config3d import ground_height

if TYPE_CHECKING:
    from .world3d import Session3D, World3D

logger = logging.getLogger(__name__)

#: The standing point from the sprite origin, in tiles (module docstring).
FOOT_X, FOOT_Y = 1.5, 2.0
#: Player::getCollisionBoundingBox from the sprite origin, pixels (collision.player_collision_rect).
BOX_X, BOX_Y, BOX_W, BOX_H = 8, 16, 32, 32
#: Tile types a 2D player cannot walk on (the reference client's rule, module docstring).
BLOCKING_TYPES: FrozenSet[int] = frozenset({4} | set(range(20, 256)))
#: Sample spacing along a 3D step, metres (= tiles).
COLLISION_STEP_M = 0.25
#: Halvings that find the contact after the last free sample: 0.25 m / 2**6, about 4 mm.
CONTACT_ITERATIONS = 6
#: A box on blocking tiles is moved by the server to the nearest free spot (Bridge.free_spot): candidates on
#: an ESCAPE_STEP_M grid within ESCAPE_RADIUS_M (8 tiles), nearest first, ties to the smaller y offset then
#: the smaller x offset. At most 2 * 32 + 1 squared = 4225 box tests per search.
ESCAPE_STEP_M = 0.25
ESCAPE_RADIUS_M = 8.0
_ESCAPE_OFFSETS = sorted(((i * ESCAPE_STEP_M, j * ESCAPE_STEP_M)
                          for i in range(-32, 33) for j in range(-32, 33)
                          if (i * i + j * j) * ESCAPE_STEP_M ** 2 <= ESCAPE_RADIUS_M ** 2),
                         key=lambda d: (d[0] * d[0] + d[1] * d[1], d[1], d[0]))
MAX_ESCAPE_CACHE = 1024
#: Fewest seconds between two prop bodies for one 3D player (a 2D client's movement tick).
PRESENCE_SEND_INTERVAL_S = 0.05
#: Degrees the heading may pass a quadrant's edge before the 2D direction turns.
DIRECTION_HYSTERESIS_DEG = 20.0
#: Tiles per second from which a 3D player walks in 2D, and how long the walk outlasts the last move.
WALK_MIN_SPEED = 0.5
IDLE_AFTER_S = 0.3
GANI_WALK, GANI_IDLE = "walk", "idle"
#: Seconds between sweeps over every player for proxies (warps and script moves carry no prop packet).
PROXY_RECONCILE_S = 0.5
#: 2D direction (0 up, 1 left, 2 down, 3 right) to 3D heading, degrees clockwise from +y (north): the
#: 3D side turns a positive angle about +z clockwise seen from above (pyReborn render/space.py:8-10).
DIRECTION_HEADING = {0: 0.0, 3: 90.0, 2: 180.0, 1: 270.0}
_QUADRANT_DIRECTION = (0, 3, 2, 1)       # heading // 90 -> direction


@dataclass(frozen=True)
class PresenceRules:
    """What a 3D presence takes part in on the 2D side (the table in the module docstring)."""

    takes_damage: bool = False
    baddy_target: bool = False
    npc_events: bool = False
    links_and_signs: bool = False
    refused_packets: FrozenSet[int] = frozenset({
        PLI.BOMBADD, PLI.BOMBDEL, PLI.HORSEADD, PLI.HORSEDEL, PLI.ARROWADD, PLI.FIRESPY,
        PLI.THROWCARRIED, PLI.CLAIMPKER, PLI.BADDYPROPS, PLI.BADDYHURT, PLI.BADDYADD,
        PLI.OPENCHEST, PLI.HURTPLAYER, PLI.EXPLOSION, PLI.ITEMTAKE, PLI.HITOBJECTS,
        PLI.SHOOT, PLI.SHOOT2, PLI.ITEMADD, PLI.ITEMDEL, PLI.BOARDMODIFY,
        PLI.NPCPROPS, PLI.NPCDEL, PLI.PUTNPC,
    })
    #: Props only the bridge may set on a presence's body (its own TCP client's are dropped).
    bridge_props: FrozenSet[int] = frozenset({
        PLPROP.X, PLPROP.Y, PLPROP.X2, PLPROP.Y2, PLPROP.Z, PLPROP.Z2, PLPROP.GMAPLEVELX,
        PLPROP.GMAPLEVELY, PLPROP.SPRITE, PLPROP.GANI, PLPROP.ATTACHNPC,
    })


PRESENCE_RULES = PresenceRules()


@dataclass
class BridgeStats:
    proxies_made: int = 0
    proxies_dropped: int = 0
    proxies_capped: int = 0       # a proxy refused at the cap
    proxy_updates: int = 0
    presence_bodies: int = 0      # prop bodies applied for 3D players
    presence_hops: int = 0        # of them, segment crossings
    presence_adopted: int = 0     # 3D player moved to its 2D spot (link, return to the gmap)
    server_moves: int = 0         # of them, because the server moved the 2D body
    moves_blocked: int = 0
    escape_searches: int = 0      # free_spot searches run (a stuck mover's repeats are cached)
    errors: int = 0


@dataclass
class Proxy:
    """A 2D player shown in the 3D scene. Read by the relay like a ``Session3D``."""

    player: Any
    key: Tuple[str, int]
    position: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    angle: float = 0.0
    nickname: str = ""
    chat: str = ""
    version: int = 0
    built_version: int = -1
    prepared: Any = None

    def state(self) -> tuple:
        return (self.position, self.angle, self.nickname, self.chat)

    def scene_object(self, player_shape: str = "") -> SceneObject:
        return SceneObject(self.key, name=clean_text("Player_" + str(self.player.account_name), 64),
                           shape=player_shape, position=self.position, axis=(0.0, 0.0, 1.0),
                           angle=self.angle, chat=self.chat, nickname=self.nickname, flags=FLAG_PLAYER)


@dataclass
class PresenceState:
    session: Any
    on_map: bool = False
    next_send: float = float("-inf")
    last_origin: Optional[Tuple[float, float]] = None
    last_at: float = 0.0
    walk_until: float = float("-inf")
    #: (level, x, y) of the body as the bridge last left it.
    applied: Optional[Tuple[Any, float, float]] = None


def client_props_body(props: Dict[int, Any]) -> bytes:
    """The PLI_PLAYERPROPS body for ``props``: the same prop encoding as the PLO packet, ids ascending."""
    return build_player_props(props)[1:-1]


def heading_degrees(axis: Tuple[float, float, float], angle: float) -> Optional[float]:
    """The heading of a rotation about a (near) vertical axis, degrees clockwise from north; None
    for a tilted axis or a value that is not finite."""
    try:
        ax, ay, az = (float(c) for c in axis)
        a = float(angle)
    except (TypeError, ValueError):
        return None
    norm = math.sqrt(ax * ax + ay * ay + az * az)
    if not (math.isfinite(norm) and math.isfinite(a)) or norm == 0 or abs(az) < 0.9 * norm:
        return None
    return math.degrees(a if az > 0 else -a) % 360.0


def direction_for_heading(heading: Optional[float], current: int) -> int:
    """The 2D direction for a 3D heading: the nearest quadrant, but ``current`` until the heading is
    DIRECTION_HYSTERESIS_DEG past its edge."""
    current = int(current) % 4
    if heading is None:
        return current
    centre = DIRECTION_HEADING[current]
    off = abs((heading - centre + 180.0) % 360.0 - 180.0)
    if off <= 45.0 + DIRECTION_HYSTERESIS_DEG:
        return current
    return _QUADRANT_DIRECTION[int(math.floor((heading + 45.0) % 360.0 // 90.0)) % 4]


class Bridge:
    """The cross-play state of one World3D (see the module docstring)."""

    def __init__(self, server: Any, world3d: "World3D", window: tilemap.Window, gmap_name: str,
                 extent: Tuple[int, int], anchor: Optional[str]) -> None:
        self.server = server
        self.world3d = world3d
        self.window = window
        self.gmap_name = gmap_name
        self.extent = extent
        self.anchor = anchor
        self.proxies: Dict[int, Proxy] = world3d.proxies
        self.presences: Dict[int, PresenceState] = {}
        self.dirty: Set[int] = set()
        self.next_reconcile = float("-inf")
        self.max_proxies = max(0, int(getattr(server.config, "max_players", 0) or 0))
        self.stats = BridgeStats()
        #: Per mover: ((spot, tiles fingerprint), free spot or None) of its last free_spot search.
        self._escapes: Dict[Any, Tuple[Tuple[Any, int], Optional[Tuple[float, float, float]]]] = {}
        self._stuck_logged: Set[Any] = set()
        terrain = world3d.scene.terrain
        self._heights = terrain.heights if terrain is not None else None
        self._square = terrain.square_size if terrain is not None else 1
        world3d.bridge = self
        server.bridge3d = self

    @classmethod
    def for_server(cls, server: Any, world3d: "World3D") -> Optional["Bridge"]:
        """The bridge for a world derived from a gmap, else None (logged)."""
        from .derive import DeriveError, plan_for
        try:
            plan = plan_for(server.config, server.world)
        except (DeriveError, tilemap.WindowError) as exc:
            logger.error("world3dcrosssee: %s; cross-play is off", exc)
            return None
        if plan.kind != "gmap":
            logger.warning("world3dcrosssee needs world3dsource = gmap:<name>; cross-play is off")
            return None
        anchor = sorted(plan.cells.items())[0][1] if plan.cells else None
        logger.info("3D cross-play on gmap %s, window %s", plan.name, plan.window.spec())
        return cls(server, world3d, plan.window, plan.name, plan.extent, anchor)

    # -- hooks ---------------------------------------------------------------------------------

    def player_changed(self, player: Any) -> None:
        """The prop handler applied a client's update (O(1); the work waits for the 3D tick)."""
        if self.world3d.sessions:
            self.dirty.add(player.id)

    def player_left(self, player: Any) -> None:
        pid = getattr(player, "id", None)
        self._drop_proxy(pid)
        st = self.presences.get(pid)
        if st is not None and st.session.player is player:
            del self.presences[pid]
            self._end_presence(player, st)

    def level_changed(self, player: Any) -> None:
        """The body's level just changed (a warp or a seam hop): off the window or the gmap the
        presence ends now, before the level's enter events."""
        st = self.presences.get(getattr(player, "id", None))
        if st is not None and st.session.player is player and self.map_cell(player) is None:
            self._end_presence(player, st)

    def refuses_client_warp(self, player: Any, level_name: str) -> bool:
        """A presence's own client may not warp it to a window segment of the gmap (nor to the gmap)."""
        if getattr(player, "presence_3d", None) is None:
            return False
        name = str(level_name)
        if name.endswith(".gmap"):
            return name[:-len(".gmap")] == self.gmap_name or name == self.gmap_name
        info = self.server.world.get_gmap_for_level(name)
        return (info is not None and info[0].name == self.gmap_name
                and self.window.contains_segment(info[1], info[2]))

    def on_attach(self, session: "Session3D", now: float) -> None:
        """A new link: the presence starts when the next tick adopts the body on the map."""
        player = session.player
        self._drop_proxy(player.id)
        self.presences[player.id] = PresenceState(session)
        self.next_reconcile = float("-inf")

    def on_detach(self, session: "Session3D") -> None:
        player = session.player
        self._escapes.pop(player.id, None)
        self._stuck_logged.discard(player.id)
        st = self.presences.get(player.id)
        if st is not None and st.session is session:
            del self.presences[player.id]
            self._end_presence(player, st)
        self.dirty.add(player.id)

    @staticmethod
    def _end_presence(player: Any, st: PresenceState) -> None:
        st.on_map = False
        st.applied = None
        if getattr(player, "presence_3d", None) is PRESENCE_RULES:
            player.presence_3d = None

    # -- geometry ------------------------------------------------------------------------------

    def ground(self, x: float, y: float) -> float:
        if self._heights is None:
            return 0.0
        return ground_height(self._heights, self._square, x, y)

    def map_cell(self, player: Any) -> Optional[Tuple[int, int]]:
        """(gx, gy) of the player's segment when it is a segment of our gmap inside the window."""
        level = getattr(player, "level", None)
        if level is None:
            return None
        gmap_info = getattr(player, "_gmap_info", None)
        info = gmap_info(level) if gmap_info is not None else \
            self.server.world.get_gmap_for_level(level.name)
        if info is None or info[0].name != self.gmap_name or not self.window.contains_segment(info[1], info[2]):
            return None
        return info[1], info[2]

    def point_for(self, local_x: float, local_y: float, cell: Tuple[int, int]) -> Optional[Tuple[float, float]]:
        """The 3D (x, y) of a 2D player at level-local (x, y) on ``cell``; None off the terrain."""
        try:
            lx, ly = float(local_x), float(local_y)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(lx) and math.isfinite(ly)) or abs(lx) > 1e4 or abs(ly) > 1e4:
            return None
        wx, wy = coords.local_to_world(lx + FOOT_X, ly + FOOT_Y, cell[0], cell[1])
        x, y = tilemap.world_to_3d(self.window, wx, wy)
        h = self.world3d.definition.half_extent
        if not (abs(x) <= h and abs(y) <= h):
            return None
        return x, y

    def origin_for(self, x: float, y: float) -> Tuple[float, float]:
        """The 2D sprite origin (world tiles, 1/16 grid, inside the map) of a 3D standing point."""
        wx, wy = tilemap.to_world(self.window, x, y, self.extent)
        return wx - FOOT_X, wy - FOOT_Y

    def _probe(self) -> Optional[Tuple[TileProbe, int, int]]:
        world = self.server.world
        level = world.get_level(self.anchor) if self.anchor else None
        if level is None:
            return None
        info = world.get_gmap_for_level(level.name)
        if info is None:
            return None
        return TileProbe(self.server, level), info[1], info[2]

    def _box_blocked(self, probe: Tuple[TileProbe, int, int], x: float, y: float) -> bool:
        return bool(self._box_tiles(probe, x, y, first=True))

    def _box_tiles(self, probe: Tuple[TileProbe, int, int], x: float, y: float,
                   first: bool = False) -> Set[Tuple[int, int]]:
        """The blocking tiles (anchor-level coordinates) the box at (x, y) touches; with ``first``, at most one."""
        tp, ax, ay = probe
        wx, wy = tilemap.to_world(self.window, x, y)
        # The box's tiles, floored (a box reaching past the map's top or left edge touches the
        # BLOCKING tiles there; the reference's truncating probe would read tile 0 instead).
        x0 = (wx - FOOT_X) * 16 + BOX_X - ax * coords.LEVEL_SIZE * 16
        y0 = (wy - FOOT_Y) * 16 + BOX_Y - ay * coords.LEVEL_SIZE * 16
        out: Set[Tuple[int, int]] = set()
        for ty in range(int(math.floor(y0 / 16)), int(math.floor((y0 + BOX_H - 1) / 16)) + 1):
            for tx in range(int(math.floor(x0 / 16)), int(math.floor((x0 + BOX_W - 1) / 16)) + 1):
                if tp.tile_type(tx, ty) in BLOCKING_TYPES:
                    out.add((tx, ty))
                    if first:
                        return out
        return out

    def blocked(self, x: float, y: float) -> bool:
        probe = self._probe()
        return probe is not None and self._box_blocked(probe, x, y)

    def collide(self, old: Tuple[float, float, float], new: Tuple[float, float, float],
                mover: Any = None) -> Tuple[float, float, float]:
        """``new``, or where the step from ``old`` stops against the tiles (module docstring).

        A box already on blocking tiles at ``old`` does not follow the step in any direction: the server
        puts it at the nearest free spot (:meth:`free_spot`, cached per ``mover``), or keeps it where it is
        when there is none.

        Axis-separated slide, x first: the step's x part is walked from ``old``, then its y part from
        where that stopped, each in COLLISION_STEP_M samples, and a blocked part stops flush against
        the blocker (CONTACT_ITERATIONS halvings after the last free sample). So pushing diagonally
        into a wall keeps the part along it, the result never lies farther along either axis than
        ``new`` (the speed clamp still holds) and the mover passes no blocking tile. The 3D client
        predicts with the same rule (pyReborn ``pyreborn3d/collide.py`` ``slide``)."""
        dx, dy = new[0] - old[0], new[1] - old[1]
        if dx == 0.0 and dy == 0.0:
            return new
        probe = self._probe()
        if probe is None:
            return new
        if self._box_blocked(probe, old[0], old[1]):
            self.stats.moves_blocked += 1
            spot = self.free_spot(old, mover)
            return spot if spot is not None else old
        x = self._reach(probe, old[0], old[1], new[0], True)
        y = self._reach(probe, x, old[1], new[1], False)
        if x == new[0] and y == new[1]:
            return new
        self.stats.moves_blocked += 1
        done = abs(x - old[0]) + abs(y - old[1])
        t = done / (abs(dx) + abs(dy))
        return (x, y, old[2] + (new[2] - old[2]) * t)

    def free_spot(self, at: Tuple[float, float, float], mover: Any = None) -> Optional[Tuple[float, float, float]]:
        """The nearest spot to ``at`` where the box touches no blocking tile, None when there is none within
        ESCAPE_RADIUS_M. Candidates lie on an ESCAPE_STEP_M grid round ``at``, nearest first, ties to the
        smaller y offset, then the smaller x offset (_ESCAPE_OFFSETS), so the answer depends on the tiles
        alone, never on which way the client pushes. Per ``mover`` the answer is kept while ``at`` and the
        tiles round it are unchanged, so a stuck mover's flood of reports costs one search."""
        probe = self._probe()
        if probe is None:
            return None
        seen = self._tiles_round(probe, at)
        if mover is not None:
            hit = self._escapes.get(mover)
            if hit is not None and hit[0] == (at, seen):
                return hit[1]
        self.stats.escape_searches += 1
        h = self.world3d.definition.half_extent
        spot = None
        for dx, dy in _ESCAPE_OFFSETS:
            x, y = at[0] + dx, at[1] + dy
            if abs(x) <= h and abs(y) <= h and not self._box_blocked(probe, x, y):
                spot = (x, y, self.ground(x, y))
                break
        if spot is None and mover not in self._stuck_logged:
            self._stuck_logged.add(mover)
            logger.info("3D cross-play: a mover at %.2f, %.2f has no free spot within %.0f m; it stays",
                        at[0], at[1], ESCAPE_RADIUS_M)
        if mover is not None:
            if len(self._escapes) >= MAX_ESCAPE_CACHE and mover not in self._escapes:
                self._escapes.pop(next(iter(self._escapes)))
            self._escapes[mover] = ((at, seen), spot)
        return spot

    def _tiles_round(self, probe: Tuple[TileProbe, int, int], at: Tuple[float, float, float]) -> int:
        """A fingerprint of the tile types within the search radius of ``at`` (one read per tile)."""
        tp, ax, ay = probe
        wx, wy = tilemap.to_world(self.window, at[0], at[1])
        tx0 = int(math.floor(wx)) - ax * coords.LEVEL_SIZE
        ty0 = int(math.floor(wy)) - ay * coords.LEVEL_SIZE
        r = int(math.ceil(ESCAPE_RADIUS_M)) + 2
        return hash(tuple(tp.tile_type(tx, ty) for ty in range(ty0 - r, ty0 + r + 1)
                          for tx in range(tx0 - r, tx0 + r + 1)))

    def _reach(self, probe: Tuple[TileProbe, int, int], x: float, y: float, end: float, along_x: bool) -> float:
        """How far a box at (x, y) gets along one axis toward ``end``: the moved coordinate (``end`` when free)."""
        start = x if along_x else y
        d = end - start
        if d == 0.0:
            return start
        n = max(1, int(math.ceil(abs(d) / COLLISION_STEP_M)))

        def free(t: float) -> bool:
            c = start + d * t
            return not (self._box_blocked(probe, c, y) if along_x else self._box_blocked(probe, x, c))
        lo = 0.0
        for i in range(1, n + 1):
            hi = i / n
            if free(hi):
                lo = hi
                continue
            for _ in range(CONTACT_ITERATIONS):
                mid = (lo + hi) / 2.0
                if free(mid):
                    lo = mid
                else:
                    hi = mid
            # The box is tested on the 1/16 grid, so the last free spot lies up to half a step past the tile's
            # edge; stop that half step back, on or before the edge itself, where the 3D client's exact boxes
            # (pyReborn ``pyreborn3d/collide.py``) stop it too.
            back = 0.5 / tilemap.QUANTUM / abs(d)
            return start + d * max(lo - back, 0.0)
        return end

    # -- the per-tick work -----------------------------------------------------------------------

    async def tick(self, now: float) -> None:
        await self._sync_presences(now)
        if not self.world3d.sessions:
            # Nobody sees proxies: keep none, and sweep as soon as a link comes.
            for pid in list(self.proxies):
                self._drop_proxy(pid)
            self.dirty.clear()
            return
        players = self.server.players
        if now >= self.next_reconcile:
            self.next_reconcile = now + PROXY_RECONCILE_S
            ids = set(players) | set(self.proxies)
        else:
            ids = self.dirty
        self.dirty = set()
        for pid in ids:
            player = players.get(pid)
            if player is None:
                self._drop_proxy(pid)
            else:
                self._refresh_proxy(player)

    def _proxy_state(self, player: Any) -> Optional[tuple]:
        if not (getattr(player, "logged_in", False) and getattr(player, "connected", True)
                and int(getattr(player, "connection_type", 0)) & PLTYPE.ANYCLIENT):
            return None
        cell = self.map_cell(player)
        if cell is None:
            return None
        x, y = absolute_position(player)
        point = self.point_for(x, y, cell)
        if point is None:
            return None
        pos = (point[0], point[1], self.ground(point[0], point[1]))
        try:
            direction = int(getattr(player, "direction", 2)) % 4
        except (TypeError, ValueError):
            direction = 2
        return (pos, math.radians(DIRECTION_HEADING[direction]),
                clean_text(getattr(player, "nickname", "") or "", 32),
                clean_text(getattr(player, "chat", "") or "", 200))

    def _refresh_proxy(self, player: Any) -> None:
        pid = player.id
        session = self.world3d.sessions.get(pid)
        state = None if session is not None else self._proxy_state(player)
        proxy = self.proxies.get(pid)
        if proxy is not None and (state is None or proxy.player is not player):
            self._drop_proxy(pid)
            proxy = None
        if state is None:
            return
        if proxy is None:
            if len(self.proxies) >= self.max_proxies:
                self.stats.proxies_capped += 1
                return
            proxy = Proxy(player, ("proxy", pid))
            self.proxies[pid] = proxy
            self.stats.proxies_made += 1
        if proxy.state() != state:
            proxy.position, proxy.angle, proxy.nickname, proxy.chat = state
            proxy.version += 1
            self.stats.proxy_updates += 1

    def _drop_proxy(self, pid: Any) -> None:
        proxy = self.proxies.pop(pid, None)
        if proxy is not None:
            self.world3d.forget_object(proxy.key)
            self.stats.proxies_dropped += 1

    # -- 3D to 2D ------------------------------------------------------------------------------

    async def _sync_presences(self, now: float) -> None:
        for pid, st in list(self.presences.items()):
            session = st.session
            if self.world3d.sessions.get(pid) is not session:
                continue
            try:
                await self._sync_one(session, st, now)
            except Exception:
                self.stats.errors += 1
                logger.exception("3D cross-play: syncing %s failed",
                                 getattr(session.player, "account_name", "?"))

    def _adopt(self, session: "Session3D", st: PresenceState, cell: Tuple[int, int], now: float) -> bool:
        """Put the 3D player at its 2D body's spot, facing its 2D direction (the correction goes to the
        client as the speed clamp's does), and start driving the body. False when the spot is off the
        terrain."""
        player = session.player
        x, y = absolute_position(player)
        point = self.point_for(x, y, cell)
        if point is None:
            return False
        pos = (point[0], point[1], self.ground(point[0], point[1]))
        if self.blocked(pos[0], pos[1]):
            # a server or script move (or the spawn) put the box on blocking tiles: the server frees it
            pos = self.free_spot(pos, player.id) or pos
        angle = math.radians(DIRECTION_HEADING[int(getattr(player, "direction", 2)) % 4])
        session.position, session.axis, session.angle = pos, (0.0, 0.0, 1.0), angle
        session.link.update_player(position=pos, axis=(0.0, 0.0, 1.0), angle=angle)
        self.world3d.hold_move(session, now)
        session.version += 1
        st.last_origin, st.last_at = self.origin_for(pos[0], pos[1]), now
        st.walk_until = float("-inf")
        st.on_map = True
        st.applied = (player.level, player.x, player.y)
        player.presence_3d = PRESENCE_RULES
        self.stats.presence_adopted += 1
        return True

    def _cell_has_level(self, gx: int, gy: int) -> bool:
        world = self.server.world
        gmap = world.get_gmap(self.gmap_name)
        if gmap is None:
            return False
        name = gmap.get_level_at(gx, gy)
        return bool(name) and world.get_level(name) is not None

    async def _sync_one(self, session: "Session3D", st: PresenceState, now: float) -> None:
        player = session.player
        cell = self.map_cell(player)
        if cell is None:
            # An interior or off the window: 3D only, and an ordinary 2D player there.
            self._end_presence(player, st)
            session.chat3d = None
            return
        if not st.on_map:
            if not self._adopt(session, st, cell, now):
                self._end_presence(player, st)
            return
        if st.applied != (player.level, player.x, player.y):
            # The bridge did not put the body there: the server moved it. Follow it in 3D.
            self.stats.server_moves += 1
            if not self._adopt(session, st, cell, now):
                self._end_presence(player, st)
            return
        if now < st.next_send:
            return
        ox, oy = self.origin_for(session.position[0], session.position[1])
        gx, gy = int(math.floor(ox / coords.LEVEL_SIZE)), int(math.floor(oy / coords.LEVEL_SIZE))
        target = (gx, gy) if (gx, gy) == cell or (self.window.contains_segment(gx, gy)
                                                   and self._cell_has_level(gx, gy)) else cell
        local_x = ox - target[0] * coords.LEVEL_SIZE
        local_y = oy - target[1] * coords.LEVEL_SIZE

        if st.last_origin is None or (ox, oy) != st.last_origin:
            if st.last_origin is not None and now > st.last_at:
                speed = math.hypot(ox - st.last_origin[0], oy - st.last_origin[1]) / (now - st.last_at)
                if speed >= WALK_MIN_SPEED:
                    st.walk_until = now + IDLE_AFTER_S
            st.last_origin, st.last_at = (ox, oy), now
        props: Dict[int, Any] = {}
        gani = GANI_WALK if now < st.walk_until else GANI_IDLE
        if gani != getattr(player, "gani", ""):
            props[PLPROP.GANI] = gani
        if session.chat3d is not None:
            props[PLPROP.CURCHAT] = session.chat3d
            session.chat3d = None
        current = int(getattr(player, "direction", 2)) % 4
        direction = direction_for_heading(heading_degrees(session.axis, session.angle), current)
        moved = target != cell or (local_x, local_y) != (player.x, player.y)
        if moved or direction != current:
            props[PLPROP.SPRITE] = direction
        if moved:
            props[PLPROP.X2] = local_x
            props[PLPROP.Y2] = local_y
            if target[0] != cell[0]:
                props[PLPROP.GMAPLEVELX] = target[0]
            if target[1] != cell[1]:
                props[PLPROP.GMAPLEVELY] = target[1]
        if not props:
            return
        st.next_send = now + PRESENCE_SEND_INTERVAL_S
        level_before = player.level
        # The handler a 2D client's PLI_PLAYERPROPS reaches, with the body it would send.
        await player._handle_player_props(client_props_body(props), from_bridge=True)
        self.stats.presence_bodies += 1
        if player.level is not level_before and player.level is not None:
            # The client's PLI_ENTERLEVEL after entering the segment (PlayerClientPackets.cpp:1459).
            await player._handle_enter_level(b"!")
            self.stats.presence_hops += 1
        st.applied = (player.level, player.x, player.y)
        # Our own chat came back through the TCP state: no second change for the link.
        session.tcp_chat = str(getattr(player, "chat", "") or "")
