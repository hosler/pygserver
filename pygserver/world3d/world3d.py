"""One 3D world per server: the scene, the linked players and the relay between them.

pygserver's own extension (the reference server has no 3D side). A 3D session is an ordinary TCP
player plus a UDP link (:class:`reborn_protocol.link3d.ServerLink`) that hangs off it:

* pairing: a link is made only for exactly one logged-in game client whose account name matches
  the connect request (case-insensitive), whose TCP peer address equals the datagram's source
  address (compared as :func:`~pygserver.admin_access.peer_ip` gives them) and whose TCP login
  password equals the connect request's password (the real clients send the same account
  password on both, in clear; a second user behind the same NAT cannot take over the link);
* a second link for the same player replaces the first; TCP logout closes the link; a link that
  closes or times out leaves the TCP session alone;
* every linked player is a GameObject (``Player_<account>``) in the other links near it, with
  the nickname and chat of the TCP player state; its position is the client's own, checked
  (finite, inside the terrain, a per-session distance budget) and clamped, never taken as is;
* the relay builds and validates each changed player's wire state once per tick and shares it
  between the recipients. One recipient gets the nearest ``MAX_RELAYED_PLAYERS`` others inside
  the interest radius (the scene's visible distance), refreshed at most every
  ``RELAY_INTERVAL_S``; a player entering or leaving it is created or deleted there. Chat and
  nickname changes of a player already in view go out on the tick they happen;
* the client's text channel goes through :mod:`.textchannel`, which maps it onto the TCP
  handlers of the same player, so a UDP peer can do nothing a TCP client of that account cannot;
* with ``world3dcrosssee`` on a world derived from a gmap, :mod:`.bridge` adds the 2D players as
  proxies to the same relay, checks each move against the 2D tiles and walks the linked player's 2D
  body (``World3D.bridge``; None otherwise, and nothing below changes).
"""
from __future__ import annotations

import hashlib
import heapq
import hmac
import logging
import math
import secrets
import time
import weakref
from collections import deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from reborn_protocol.link3d import oob
from reborn_protocol.link3d.objects import section_bit
from reborn_protocol.link3d.scene import FLAG_PLAYER, PreparedObject, SceneObject, clean_text, prepare_object
from reborn_protocol.link3d.server_link import (ClientUpdate, LinkClosed, MissionProgress, RemoteCommandReceived,
                                                ServerLink, ServerLinkState, TerrainRequested, TextReceived)

from ..admin_access import peer_ip
from ..protocol.constants import PLTYPE
from .config3d import World3DDef
from .budget import TokenBucket
from .textchannel import TextChannel

if TYPE_CHECKING:
    from ..player import Player

logger = logging.getLogger(__name__)

Address = Tuple[str, int]

#: Fastest a player may move (metres per second), the time span the distance budget may build up
#: over, and one fixed slack for rounding and a late packet. The budget is per session: it refills
#: at MAX_SPEED_MPS and holds at most MAX_SPEED_MPS * MAX_SPEED_WINDOW_S + MOVE_SLACK_M, however
#: many updates arrive.
MAX_SPEED_MPS = 40.0
MAX_SPEED_WINDOW_S = 1.0
MOVE_SLACK_M = 1.0
MOVE_BUDGET_M = MAX_SPEED_MPS * MAX_SPEED_WINDOW_S + MOVE_SLACK_M
#: A clamp that leaves the mover where it stood sends it back this far against the refused step: a
#: correction is then never a position the client reported, so the client can tell it from a late
#: copy of its own report (pyReborn ``pyreborn3d/play.py``). Within NUDGE_SAME_M counts as where it stood.
CORRECTION_NUDGE_M = 0.01
NUDGE_SAME_M = 1e-3
#: After the server moves a linked player (``World3D.hold_move``), the client's reports are refused until one
#: lands within ADOPT_TAKEN_M of the new spot (it took the move) or ADOPT_HOLD_S pass. The real client does
#: the mirror image: it ignores its own reports for about two seconds after a server move
#: (third-party/Graal_analysis/torque/3d-state-authority-420r6-2026-11-25.md).
ADOPT_TAKEN_M = 1.0
ADOPT_HOLD_S = 2.0
#: Links one source IP may hold at once.
MAX_LINKS_PER_IP = 2
#: Per link: datagrams handed to the link (over it the endpoint drops and counts, nothing else).
LINK_DATAGRAM_RATE, LINK_DATAGRAM_BURST = 100, 200
#: The relay: other players one recipient sees at most, how often its view and the positions in
#: it are refreshed, and the interest radius (the scene's visible distance, clamped; players
#: already in view leave only past LEAVE_FACTOR times it, so one at the edge does not flicker).
MAX_RELAYED_PLAYERS = 64
RELAY_INTERVAL_S = 0.1
DEFAULT_INTEREST_M = 500.0
MIN_INTEREST_M, MAX_INTEREST_M = 32.0, 2048.0
LEAVE_FACTOR = 1.1
_CHAT = section_bit(9)
#: Scene objects are ghosted nearest-first, a few at a time, not all at once. The link writes at most
#: one 400-byte datagram per SEND_INTERVAL_S (reborn_protocol.link3d.server_link: PACKET_BYTES,
#: SEND_INTERVAL_S) and the ghost section writes creates lowest index first, before any update, so
#: ghosting the whole world at once would hand out indices in scene order and queue every player
#: update behind 255 creates. A derived object's create is about 67 bytes: a packet holds about two
#: while terrain events take their 60 % share and about five after. The feed keeps this many creates
#: waiting in the link (FEED_WITH_TERRAIN while terrain chunks are still going out, FEED_ALONE after),
#: which fills every packet, gives the nearest objects the lowest indices and leaves a packet little
#: backlog to queue an update behind.
FEED_WITH_TERRAIN = 4
FEED_ALONE = 8
FEED_FIRST = 4
#: The queue is sorted again when the player has moved this far (metres) from the last sort.
RESORT_M = 16.0


@dataclass
class World3DStats:
    links_made: int = 0
    links_replaced: int = 0
    links_closed: int = 0
    link_errors: int = 0          # an exception while serving one link (that link is closed)
    pair_no_player: int = 0       # valid connect request, no (or more than one) matching TCP player
    pair_bad_password: int = 0
    pair_limit: int = 0           # per-IP or total link cap reached
    moves_clamped: int = 0
    ghosts_refused: int = 0
    commands_ignored: int = 0


@dataclass
class Session3D:
    """One linked player."""

    player: "Player"
    link: ServerLink
    address: Address
    ip: str
    position: Tuple[float, float, float]
    axis: Tuple[float, float, float] = (0.0, 0.0, 1.0)
    angle: float = 0.0
    last_move: float = 0.0
    nickname: str = ""
    chat: str = ""
    tcp_chat: str = ""
    #: A chat line the 3D client typed, waiting for the cross-play bridge to put it on the 2D player.
    chat3d: Optional[str] = None
    version: int = 0
    weapons_sent: Set[str] = field(default_factory=set)
    #: Weapons (lower-case names) waiting for the link's byte budget, and what was sent (textchannel.py).
    weapon_queue: Deque[str] = field(default_factory=deque)
    weapons_pushed: bool = False
    weapon_retry_since: Optional[float] = None
    text_bucket: TokenBucket = field(default_factory=lambda: TokenBucket(5.0, 10.0))
    rx_bucket: TokenBucket = field(default_factory=lambda: TokenBucket(LINK_DATAGRAM_RATE, LINK_DATAGRAM_BURST))
    #: This link's own challenge requests (21-byte replies): 1/s, burst 2, shared with nothing.
    challenge_bucket: TokenBucket = field(default_factory=lambda: TokenBucket(1.0, 2.0))
    #: Metres the player may still move, as of ``move_budget_at``.
    move_budget: float = MOVE_BUDGET_M
    move_budget_at: float = 0.0
    #: The relayed object and its wire state, built once per change (``built_version``).
    prepared: Optional[PreparedObject] = None
    built_version: int = -1
    #: As a recipient: the other players in view (key -> their ``built_version`` sent here) and
    #: when the view is refreshed next.
    visible: Dict[Tuple[str, int], int] = field(default_factory=dict)
    next_relay: float = float("-inf")
    #: Scene objects not ghosted yet, farthest first (``pop()`` is the nearest), and the position the
    #: order was made for.
    queue: List[SceneObject] = field(default_factory=list)
    queue_origin: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    #: Ground-cover replicators not ghosted yet (first in front): they follow the last scene object.
    cover: Deque[Any] = field(default_factory=deque)
    #: A server move the client has not taken yet, and until when it is held (``World3D.hold_move``).
    hold: Optional[Tuple[float, float, float]] = None
    hold_until: float = 0.0
    #: Link events of a datagram that wait for the next service (moves are handled on arrival).
    held: List[Any] = field(default_factory=list)

    key: Tuple[str, int] = field(init=False)

    def __post_init__(self) -> None:
        self.key = ("player", self.player.id)

    def scene_object(self, player_shape: str = "") -> SceneObject:
        # Name and shape come from the server side (the TCP account, the world's player shape),
        # never from the client's own-object sections: other clients request a shape as a file.
        return SceneObject(self.key, name=clean_text("Player_" + str(self.player.account_name), 64),
                           shape=player_shape, position=self.position, axis=self.axis, angle=self.angle,
                           chat=clean_text(self.chat, 200), nickname=clean_text(self.nickname, 32),
                           flags=FLAG_PLAYER)


class World3D:
    def __init__(self, server: Any, definition: World3DDef, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.server = server
        self.definition = definition
        self.scene = definition.scene
        self.clock = clock
        self.sessions: Dict[int, Session3D] = {}
        self.by_address: Dict[Address, Session3D] = {}
        self.stats = World3DStats()
        self.text = TextChannel(self)
        #: Where datagrams go (set by the endpoint); a world with no endpoint sends nothing.
        self.send: Callable[[bytes, Address], None] = lambda data, address: None
        self.interest_radius = _interest_radius(self.scene)
        self._password_key = secrets.token_bytes(32)
        self._passwords: "weakref.WeakKeyDictionary[Any, bytes]" = weakref.WeakKeyDictionary()
        #: Cross-play (``world3dcrosssee``, :mod:`.bridge`): the bridge, and the 2D players it shows
        #: here (player id -> proxy). Both stay empty without it, and the relay is links-only.
        self.bridge: Any = None
        self.proxies: Dict[int, Any] = {}

    # -- TCP side hooks -------------------------------------------------------------------

    def _password_tag(self, password: str) -> bytes:
        return hmac.new(self._password_key, password.encode("latin-1", "replace"), hashlib.sha256).digest()

    def remember_login(self, player: "Player", password: str) -> None:
        """Keep a keyed digest (never the text) of the password the TCP login carried."""
        try:
            self._passwords[player] = self._password_tag(password if isinstance(password, str) else "")
        except TypeError:
            pass

    def player_left(self, player: "Player") -> None:
        """TCP logout: the player's link closes with it."""
        session = self.sessions.get(getattr(player, "id", None))
        if session is not None and session.player is player:
            self.detach(session, "logged out")
        if self.bridge is not None:
            self.bridge.player_left(player)

    # -- pairing ---------------------------------------------------------------------------

    def find_player(self, request: oob.ConnectRequest, address: Address) -> Optional["Player"]:
        """The one logged-in game client this connect request may link to, else ``None``."""
        account = request.args[0] if request.args else ""
        ip = peer_ip(address[0])
        if not account or ip is None:
            return None
        wanted = account.lower()
        matches = [p for p in list(self.server.players.values())
                   if getattr(p, "logged_in", False) and getattr(p, "connected", True)
                   and int(getattr(p, "connection_type", 0)) & PLTYPE.ANYCLIENT
                   and str(getattr(p, "account_name", "")).lower() == wanted
                   and peer_ip(p.remote_ip) == ip]
        if len(matches) != 1:
            self.stats.pair_no_player += 1
            return None
        player = matches[0]
        tag = self._passwords.get(player)
        if tag is None or not hmac.compare_digest(tag, self._password_tag(request.password)):
            self.stats.pair_bad_password += 1
            return None
        return player

    def link_allowed(self, player: "Player", ip: str) -> bool:
        """At most two links per source IP and the player cap overall (a replacement does not count)."""
        old = self.sessions.get(player.id)
        others = [s for s in self.sessions.values() if s is not old]
        cap = max(0, int(getattr(self.server.config, "max_players", 0)))
        if len(others) >= cap or sum(1 for s in others if s.ip == ip) >= MAX_LINKS_PER_IP:
            self.stats.pair_limit += 1
            return False
        return True

    def attach(self, player: "Player", request: oob.ConnectRequest, address: Address, now: float) -> Session3D:
        """Make the link for a paired request (replacing the player's old one) and ghost everyone in."""
        old = self.sessions.get(player.id)
        if old is not None:
            self.stats.links_replaced += 1
            self.detach(old, "replaced by a new link")
        # The scene without its objects: they follow nearest-first (_feed), and the replicators
        # (ground cover, up to 16 ghosts the client grows pieces from) after the last object.
        link = ServerLink(request, now, replace(self.scene, objects=[], replicators=[]), address=address)
        session = Session3D(player, link, address, peer_ip(address[0]) or address[0],
                            position=tuple(link.player.position), last_move=now,
                            nickname=str(getattr(player, "nickname", "") or ""),
                            chat=str(getattr(player, "chat", "") or ""), move_budget_at=now)
        session.tcp_chat = session.chat
        session.queue = list(self.scene.objects)
        session.cover = deque(self.scene.replicators)
        self._sort_queue(session)
        self._feed(session, FEED_FIRST)
        terrain = self.scene.terrain
        if terrain is not None and terrain.material_names:
            # The terrain's texture names as a comma list on the text channel (link-spec 2.8,
            # terrain-512.md:188-196): the client asks for each by bare name over TCP.
            link.send_text("", "setmaterials", "", ",".join(terrain.material_names))
        session.axis, session.angle = tuple(link.player.axis), link.player.angle
        # The next service builds its object and its view; the others pick it up on their next
        # view refresh (at most RELAY_INTERVAL_S away).
        self.sessions[player.id] = session
        self.by_address[address] = session
        self.stats.links_made += 1
        if self.bridge is not None:
            self.bridge.on_attach(session, now)
        logger.info("3D link for %s from %s:%d", player.account_name, address[0], address[1])
        return session

    def detach(self, session: Session3D, reason: str) -> None:
        """Forget a link: its disconnect goes out, its object leaves every other link. Idempotent."""
        if self.sessions.get(session.player.id) is session:
            del self.sessions[session.player.id]
        if self.by_address.get(session.address) is session:
            del self.by_address[session.address]
        link = session.link
        if link.state is ServerLinkState.LINKED:
            link.close(reason)
        try:
            for data in link.poll(self.clock()):
                self.send(data, session.address)
        except Exception:   # a link that already failed may fail again on its way out
            pass
        self.forget_object(session.key)
        if self.bridge is not None:
            self.bridge.on_detach(session)
        self.stats.links_closed += 1
        logger.info("3D link for %s closed: %s", getattr(session.player, "account_name", "?"), reason)

    # -- the per-tick work -----------------------------------------------------------------

    async def service(self, now: float, budget: int) -> int:
        """Poll every link once (at most one datagram each, ``budget`` in total), handle its
        events and relay changed players. An exception in one link closes that link only."""
        sent = 0
        for session in list(self.sessions.values()):
            if self.sessions.get(session.player.id) is not session:
                continue
            try:
                player = session.player
                if not getattr(player, "logged_in", False) or not getattr(player, "connected", True):
                    self.detach(session, "logged out")
                    continue
                if sent < budget:
                    for data in session.link.poll(now):
                        self.send(data, session.address)
                        sent += 1
                held, session.held = session.held, []
                for ev in held + session.link.drain_events():
                    await self._on_event(session, ev, now)
                if self.sessions.get(player.id) is not session:
                    continue
                if session.link.state is ServerLinkState.CLOSED:
                    self.detach(session, "closed")
                    continue
                self.text.pump(session, now)
                self._pull_tcp_state(session)
            except Exception:
                self.stats.link_errors += 1
                logger.exception("3D link for %s failed; closing it", getattr(session.player, "account_name", "?"))
                self.detach(session, "server error")
        if self.bridge is not None:
            try:
                await self.bridge.tick(now)
            except Exception:
                logger.exception("3D cross-play bridge tick failed")
        self._relay(now)
        for session in list(self.sessions.values()):
            if (session.queue or session.cover) and not _updates_waiting(session.link):
                target = FEED_WITH_TERRAIN if session.link.terrain_pending else FEED_ALONE
                if session.queue:
                    self._feed(session, target - _creates_waiting(session.link))
                else:
                    self._feed_cover(session, target - _creates_waiting(session.link))
        return sent

    # -- scene objects, nearest first ------------------------------------------------------

    def _sort_queue(self, session: Session3D) -> None:
        px, py, pz = session.position
        session.queue_origin = session.position
        session.queue.sort(key=lambda o: -((o.position[0] - px) ** 2 + (o.position[1] - py) ** 2
                                           + (o.position[2] - pz) ** 2))

    def _feed(self, session: Session3D, count: int) -> None:
        """Ghost the ``count`` scene objects nearest the player (re-sorted when it moved far)."""
        queue = session.queue
        if not queue or count <= 0:
            return
        ox, oy, oz = session.queue_origin
        x, y, z = session.position
        if (x - ox) ** 2 + (y - oy) ** 2 + (z - oz) ** 2 > RESORT_M * RESORT_M:
            self._sort_queue(session)
        for _ in range(min(count, len(queue))):
            obj = queue.pop()
            if not session.link.upsert_object(obj):
                self.stats.ghosts_refused += 1

    def _feed_cover(self, session: Session3D, count: int) -> None:
        """Ghost the next ``count`` ground-cover replicators (only once every scene object is out)."""
        for _ in range(min(max(count, 0), len(session.cover))):
            if not session.link.upsert_replicator(session.cover.popleft()):
                self.stats.ghosts_refused += 1

    def receive(self, session: Session3D, data: bytes, now: float) -> None:
        """A datagram from a linked address; one link's failure closes that link only."""
        try:
            session.link.datagram_received(data, now)
            if session.link.stats.internal_errors:
                raise RuntimeError("link internal error")
            self._take_moves(session, now)
        except Exception:
            self.stats.link_errors += 1
            self.detach(session, "server error")

    def _take_moves(self, session: Session3D, now: float) -> None:
        """Handle the datagram's moves now; its other events wait for the next service.

        The link keeps the own object's snapshot (what a correction writes) equal to the client's
        latest report (``ServerLink._apply_client_state``), so a correction made in one service and
        a report that arrives before the next datagram goes out would send the client its own
        report back instead of the correction. Checking each report as it arrives keeps the
        snapshot equal to the position this server holds after every datagram."""
        for ev in session.link.drain_events():
            if isinstance(ev, ClientUpdate):
                self._on_move(session, ev, now)
            else:
                session.held.append(ev)

    async def _on_event(self, session: Session3D, ev: Any, now: float) -> None:
        if isinstance(ev, ClientUpdate):
            self._on_move(session, ev, now)
        elif isinstance(ev, TextReceived):
            await self.text.handle(session, ev)
        elif isinstance(ev, RemoteCommandReceived):
            self.stats.commands_ignored += 1
        elif isinstance(ev, LinkClosed):
            self.detach(session, ev.reason)
        elif isinstance(ev, MissionProgress):
            if ev.step == "control_delivered":
                self.text.push_weapons(session)      # after the control object, once per link
            logger.debug("3D link %s: %s", session.player.account_name, ev)
        elif isinstance(ev, TerrainRequested):
            logger.debug("3D link %s: %s", session.player.account_name, ev)

    # -- server to client text: flags and weapon-addressed text ----------------------------

    def mirror_flag(self, player: "Player", name: str, value: Any) -> None:
        """The server sent ``player`` a flag set (``value``; ``True`` is a bare flag) or unset
        (``None``): the same on the player's 3D link, if it has one."""
        session = self.sessions.get(getattr(player, "id", None))
        if session is not None and session.player is player:
            self.text.send_flag(session, name, value)

    def mirror_server_flag(self, name: str, value: Any) -> None:
        """A server flag went to every player: each link gets it as ``serverr.`` (``server.`` is
        blanked by a 5.12 client's reads)."""
        readable = self.text.readable_name(name)
        for session in list(self.sessions.values()):
            self.text.send_flag(session, readable, value)

    def mirror_server_text(self, player: "Player", fields: List[str]) -> None:
        """The server sent ``player`` text for a weapon (PLO_SERVERTEXT fields): a weapon-addressed
        message on the player's link."""
        session = self.sessions.get(getattr(player, "id", None))
        if session is not None and session.player is player:
            self.text.send_weapon_text(session, fields)

    def mirror_trigger(self, player: "Player", target: str, kind: str, action: str, params: str) -> None:
        """A trigger the server sent ``player`` for a weapon (``kind`` ``weapon``): the same as a
        server trigger line on the player's link."""
        session = self.sessions.get(getattr(player, "id", None))
        if session is not None and session.player is player:
            self.text.send_trigger(session, target, kind, action, params)

    def _on_move(self, session: Session3D, ev: ClientUpdate, now: float) -> None:
        d = self.definition
        old = session.position
        want = tuple(float(c) for c in ev.position)
        if not all(math.isfinite(c) for c in want):
            want = old
        if session.hold is not None:
            if math.dist(want, session.hold) <= ADOPT_TAKEN_M or now >= session.hold_until:
                session.hold = None
            else:
                # Written before the client saw the server's move: refused, and the move stands (the link
                # copied the report into its snapshot; put the held position back).
                session.link.update_player(position=old)
                if self._take_chat(session, ev):
                    session.version += 1
                return
        # Speed: one distance budget per session, refilled at MAX_SPEED_MPS (a clock going
        # backwards adds nothing), so the number of updates per tick changes nothing.
        if now > session.move_budget_at:
            session.move_budget = min(MOVE_BUDGET_M,
                                      session.move_budget + MAX_SPEED_MPS * (now - session.move_budget_at))
            session.move_budget_at = now
        allowance = max(session.move_budget, 0.0)
        delta = [w - o for w, o in zip(want, old)]
        dist = math.sqrt(sum(c * c for c in delta))
        pos = want
        if dist > allowance:
            pos = tuple(o + c * allowance / dist for o, c in zip(old, delta)) if dist > 0 else old
        session.move_budget = allowance - min(dist, allowance)
        h = d.half_extent
        pos = (max(-h, min(h, pos[0])), max(-h, min(h, pos[1])), max(d.min_z, min(d.max_z, pos[2])))
        if self.bridge is not None:
            # Cross-play: the step against the 2D tiles, after the speed and box clamp (bridge.py).
            pos = self.bridge.collide(old, pos, session.player.id)
        clamped = any(abs(a - b) > 1e-6 for a, b in zip(pos, want))
        if (clamped and math.hypot(pos[0] - old[0], pos[1] - old[1]) < NUDGE_SAME_M
                and session.move_budget >= CORRECTION_NUDGE_M):
            pos = self._nudged(old, want)
            session.move_budget -= math.dist(pos, old)            # the nudge is a move like any other
        changed = pos != old or tuple(ev.player.axis) != session.axis or ev.player.angle != session.angle
        session.position = pos
        session.axis, session.angle = tuple(ev.player.axis), float(ev.player.angle)
        session.last_move = now
        if clamped:
            self.stats.moves_clamped += 1
            session.link.update_player(position=pos)
        if self._take_chat(session, ev):
            changed = True
        if changed:
            session.version += 1

    def _take_chat(self, session: Session3D, ev: ClientUpdate) -> bool:
        """The report's chat line, when it carries one (and the player may chat): True when taken."""
        if not ev.sections & _CHAT or getattr(session.player, "is_muted", False):
            return False
        session.chat = clean_text(ev.player.chat, 200)
        if self.bridge is not None:
            session.chat3d = session.chat
        return True

    def hold_move(self, session: Session3D, now: float) -> None:
        """The server moved the linked player (the bridge adopted its 2D spot): reports the client wrote before it
        saw the move are refused until one lands within ADOPT_TAKEN_M of it, or for ADOPT_HOLD_S."""
        session.hold, session.hold_until = session.position, now + ADOPT_HOLD_S

    def _nudged(self, old: Tuple[float, float, float], want: Tuple[float, float, float]) -> Tuple[float, float, float]:
        """``old`` moved CORRECTION_NUDGE_M against the step toward ``want``, when that spot is inside the box
        and free of the 2D tiles, when ``old`` itself is free; else ``old``."""
        dx, dy = want[0] - old[0], want[1] - old[1]
        n = math.hypot(dx, dy)
        if n < 1e-9:
            return old
        p = (old[0] - dx / n * CORRECTION_NUDGE_M, old[1] - dy / n * CORRECTION_NUDGE_M, old[2])
        h = self.definition.half_extent
        if abs(p[0]) > h or abs(p[1]) > h:
            return old
        bridge = self.bridge
        if bridge is not None and (bridge.blocked(old[0], old[1]) or bridge.blocked(p[0], p[1])):
            return old                                      # only from a free spot, and never onto tiles
        return p

    def _pull_tcp_state(self, session: Session3D) -> None:
        player = session.player
        nick = str(getattr(player, "nickname", "") or "")
        chat = str(getattr(player, "chat", "") or "")
        if nick != session.nickname:
            session.nickname = nick
            session.version += 1
        if chat != session.tcp_chat:
            session.tcp_chat = chat
            session.chat = chat
            session.version += 1

    # -- the relay ---------------------------------------------------------------------------

    def forget_object(self, key: Tuple[str, int]) -> None:
        """A relayed object is gone: it leaves every link that shows it."""
        for other in self.sessions.values():
            if other.visible.pop(key, None) is not None:
                other.link.remove_object(key)

    def _relay(self, now: float) -> None:
        sessions = list(self.sessions.values())
        if not sessions:
            return
        # Linked players and the bridge's proxies of 2D players go through the same relay: built
        # once per change, the same interest radius, refresh rate and nearest-K cap.
        sources: List[Any] = sessions + list(self.proxies.values()) if self.proxies else sessions
        shape = self.scene.player_shape
        urgent: List[Any] = []
        for s in sources:
            if s.built_version == s.version:
                continue
            prepared = prepare_object(s.scene_object(shape))
            prev = s.prepared
            if prev is not None and (prev.state.chat, prev.state.nickname) != (prepared.state.chat,
                                                                                prepared.state.nickname):
                urgent.append(s)
            s.prepared, s.built_version = prepared, s.version
        enter = self.interest_radius ** 2
        leave = (self.interest_radius * LEAVE_FACTOR) ** 2
        for r in sessions:
            if now >= r.next_relay:
                r.next_relay = now + RELAY_INTERVAL_S - 1e-6
                self._refresh_view(r, sources, enter, leave)
            else:
                for o in urgent:     # chat and nickname of players in view: this tick, not later
                    if o is not r and o.key in r.visible:
                        self._send_state(r, o)

    def _refresh_view(self, r: Session3D, sessions: List[Any], enter: float, leave: float) -> None:
        rx, ry, rz = r.position
        visible = r.visible
        near: List[Tuple[float, Any]] = []
        for o in sessions:
            if o is r or o.prepared is None:
                continue
            ox, oy, oz = o.position
            d2 = (ox - rx) ** 2 + (oy - ry) ** 2 + (oz - rz) ** 2
            if d2 <= (leave if o.key in visible else enter):
                near.append((d2, o))
        if len(near) > MAX_RELAYED_PLAYERS:
            near = heapq.nsmallest(MAX_RELAYED_PLAYERS, near, key=lambda e: e[0])
        want = {o.key: o for _, o in near}
        for key in [k for k in visible if k not in want]:
            del visible[key]
            r.link.remove_object(key)
        link = r.link
        for key, o in want.items():
            have = visible.get(key)
            if have is None:
                if link.upsert_prepared(o.prepared):        # type: ignore[arg-type]
                    visible[key] = o.built_version
                else:
                    self.stats.ghosts_refused += 1
            elif have != o.built_version:
                visible[key] = o.built_version
                link.upsert_prepared(o.prepared)  # type: ignore[arg-type]

    def _send_state(self, r: Session3D, o: Any) -> None:
        """Hand ``o``'s shared, already validated state to the ghost ``r`` holds of it."""
        r.visible[o.key] = o.built_version
        r.link.upsert_prepared(o.prepared)  # type: ignore[arg-type]

    def close_all(self, reason: str = "server shutting down") -> None:
        for session in list(self.sessions.values()):
            self.detach(session, reason)


def _creates_waiting(link: ServerLink) -> int:
    """Ghost creates the link has accepted and not yet written to a datagram."""
    return link.ghost_creates_waiting


def _updates_waiting(link: ServerLink) -> int:
    """Ghost updates (a player's move, chat, nickname) the link has not yet written. A datagram writes
    its creates first, so while one waits the feed adds no creates: the update gets the next packet."""
    return link.ghost_updates_waiting


def _interest_radius(scene: Any) -> float:
    sky = getattr(scene, "sky", None)
    radius = getattr(sky, "visible_distance", None) if sky is not None else None
    if not isinstance(radius, (int, float)) or not math.isfinite(radius) or radius <= 0:
        radius = DEFAULT_INTEREST_M
    return min(max(float(radius), MIN_INTEREST_M), MAX_INTEREST_M)
