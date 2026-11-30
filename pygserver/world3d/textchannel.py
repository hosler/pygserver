"""The 3D client's text channel, server side.

The client sends one ``events`` message (s1 and s3 empty) whose lines are ``w <weapon>``,
``s <name>=<value>`` and ``t <kind>,<name>,<params>`` (link-spec 2.8). The lines are read by the
shared codec (``reborn_protocol.link3d.textproto``) and what it refuses is counted, never raised.
Only that is accepted:

* ``s``: the TCP flag-set handler of the same player (PLI_FLAGSET), with its rules (protected
  ``clientr.``/``serverr.`` flags, ``server.`` flags, ``dontaddserverflags``);
* ``t``: by kind (``textproto.route_for_kind``). ``weapon`` and ``gui`` become the action
  ``serverside,<name>,<params>`` and ``npc`` becomes ``servernpc,<name>,<params>``; both go
  through the TCP trigger-action path of the same player (``Player._dispatch_trigger_action``,
  so the same checks) at the player's 2D position, and are NOT relayed to the players of the
  level, as a TCP ``triggerserver`` is (handlers/chat.py). ``rc`` and ``torque`` are dropped and
  counted; a kind no source names is counted apart;
* ``w``: a weapon the world lists in ``weapons3d`` is sent as ``addweapon`` (time stamp) then
  ``weaponscript`` (its compiled GS2 container), once per link. A 3D weapon is delivered over
  this link only: it is never added to ``player.weapons``, never saved with the account and never
  announced on TCP, so a 2D client of the same account never gets it.

So a UDP peer can do exactly what a TCP client of that account can, nothing more. Messages are
rate limited per link and bounded in size and line count, weapon pushes by bytes per account in a
time window (a reconnect does not reset it) and per second; everything else is counted and dropped. The ``o`` (object) and ``g``
(getclass/getgani) lines some notes name are refused by the codec; they are counted separately
(``object_lines``, ``getclass_lines``) to show whether real clients send them.
"""
from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from reborn_protocol.link3d import textproto
from reborn_protocol.link3d.server_link import ServerLink, ServerLinkState

from .budget import TokenBucket

if TYPE_CHECKING:
    from .world3d import Session3D, World3D

logger = logging.getLogger(__name__)

MAX_TEXT_BYTES = 4096
MAX_LINES = 16
MAX_WEAPONS_ANNOUNCED = 256
#: A pushed script above this is skipped (the link's send queue holds about 180 KiB at once).
MAX_PUSH_SCRIPT_BYTES = 128 * 1024
#: Script bytes per ACCOUNT in one window, and per second (the burst fits the largest script).
#: The budget belongs to the account, so a reconnect does not send the whole push again.
MAX_ACCOUNT_PUSH_BYTES = 1 << 20
PUSH_WINDOW_S = 600.0
MAX_LEDGERS = 512
PUSH_BYTES_PER_S = 64 * 1024
PUSH_BYTES_BURST = MAX_PUSH_SCRIPT_BYTES + 1024
#: Seconds a weapon that the link's queue cannot take yet is retried before it is dropped. (Time, not
#: ticks: a failed send spends no budget, so the retry rate is the tick rate.)
PUSH_RETRY_S = 60.0
#: Flags sent to a new link as ``set`` lines, in all.
MAX_FLAG_SNAPSHOT = 64
#: ``server.x`` is sent as ``serverr.x`` (a 5.12 client blanks reads of ``server.*``).
SERVER_FLAG_PREFIX, SERVER_FLAG_READABLE = "server.", "serverr."


class PushLedger:
    """One account's weapon push budget: bytes per second and bytes per window."""

    __slots__ = ("bucket", "window_start", "window_bytes")

    def __init__(self) -> None:
        self.bucket = TokenBucket(PUSH_BYTES_PER_S, PUSH_BYTES_BURST)
        self.window_start: Optional[float] = None
        self.window_bytes = 0

    def roll(self, now: float) -> None:
        if self.window_start is None or now - self.window_start >= PUSH_WINDOW_S or now < self.window_start:
            self.window_start, self.window_bytes = now, 0

    def over_window(self, now: float, size: int) -> bool:
        self.roll(now)
        return self.window_bytes + size > MAX_ACCOUNT_PUSH_BYTES

    def spend(self, size: int) -> None:
        self.bucket.spend(size)
        self.window_bytes += size


@dataclass
class TextStats:
    messages: int = 0
    refused: int = 0          # wrong s1/s2/s3, too large, too many lines, over the rate
    flags: int = 0
    triggers: int = 0         # serverside and servernpc triggers handed on
    weapons: int = 0          # weapon requests answered or queued
    unknown_lines: int = 0
    dropped_triggers: int = 0     # kinds rc and torque
    unknown_kinds: int = 0        # a trigger kind no source names
    line_refusals: Dict[str, int] = field(default_factory=dict)   # codec refusal reason -> lines
    object_lines: int = 0         # `o ` lines (refused by the codec)
    getclass_lines: int = 0       # `g ` lines (refused by the codec)
    weapon_requests_ignored: int = 0   # `w` for a weapon not listed, or already sent
    weapons_skipped: int = 0      # listed but no GS2 bytecode, too large, or over a bound
    weapons_pushed: int = 0
    push_bytes: int = 0
    flags_mirrored: int = 0
    flags_mirror_refused: int = 0
    texts_mirrored: int = 0


class TextChannel:
    def __init__(self, world: "World3D") -> None:
        self.world = world
        self.stats = TextStats()
        self._ledgers: Dict[str, PushLedger] = {}

    def account_ledger(self, account: str) -> PushLedger:
        """The push budget of an account (case-insensitive), kept across its links."""
        key = str(account).lower()
        ledger = self._ledgers.get(key)
        if ledger is None:
            if len(self._ledgers) >= MAX_LEDGERS:
                now = self.world.clock()
                for k in [k for k, v in self._ledgers.items()
                          if v.window_start is None or now - v.window_start >= PUSH_WINDOW_S]:
                    del self._ledgers[k]
            ledger = self._ledgers[key] = PushLedger()
        return ledger

    # -- client to server ------------------------------------------------------------------

    async def handle(self, session: "Session3D", msg: Any) -> None:
        self.stats.messages += 1
        now = self.world.clock()
        if (msg.s1 or msg.s3 or msg.s2 != "events" or len(msg.data) > MAX_TEXT_BYTES
                or not session.text_bucket.take(now) or msg.data.count(b"\n") >= MAX_LINES):
            self.stats.refused += 1
            return
        parsed = ServerLink.parse_text_message(msg)
        if isinstance(parsed, textproto.Refusal):
            self.stats.refused += 1
            return
        self._count_refusals(parsed, msg.data)
        for line in parsed.lines:
            player = session.player
            if (self.world.sessions.get(player.id) is not session or not getattr(player, "logged_in", False)
                    or not getattr(player, "connected", True)):
                return
            if isinstance(line, textproto.FlagSet):
                self.stats.flags += 1
                # PLI_FLAGSET body: the flag text (handlers/chat.py _handle_flag_set).
                await player._handle_flag_set(f"{line.name}={line.value}".encode("latin-1", "replace"))
            elif isinstance(line, textproto.Trigger):
                await self._trigger(player, line)
            elif isinstance(line, textproto.WeaponRequest):
                self.request_weapon(session, line.weapon)

    def _count_refusals(self, parsed: "textproto.ParsedLines", data: bytes) -> None:
        stats = self.stats
        for reason, n in parsed.refused.items():
            stats.line_refusals[reason] = stats.line_refusals.get(reason, 0) + n
        unknown_code = parsed.refused.get(textproto.UNKNOWN_CODE, 0)
        other = unknown_code
        for raw in data.split(b"\n"):
            if raw[:2] == b"o ":
                stats.object_lines += 1
                other -= 1
            elif raw[:2] == b"g ":
                stats.getclass_lines += 1
                other -= 1
        stats.unknown_lines += sum(parsed.refused.values()) - unknown_code + max(other, 0)

    async def _trigger(self, player: Any, line: "textproto.Trigger") -> None:
        route = textproto.route_for_kind(line.kind)
        if route is None:
            self.stats.unknown_kinds += 1
            return
        if route == textproto.ROUTE_DROP:
            self.stats.dropped_triggers += 1
            return
        # The TCP triggeraction text: `serverside,<weapon>,<params>` runs the weapon's serverside
        # `actionserverside`, `servernpc,<npc>,<params>` the NPC's (server.handle_trigger_action).
        action = ",".join((route, line.name) + tuple(line.params))
        self.stats.triggers += 1
        x, y = (float(getattr(player, a, 0.0) or 0.0) for a in ("x", "y"))
        await player._dispatch_trigger_action(x if math.isfinite(x) else 0.0, y if math.isfinite(y) else 0.0,
                                              action, relay=False)

    # -- weapons ---------------------------------------------------------------------------

    def push_weapons(self, session: "Session3D") -> None:
        """The control object is delivered: queue every listed weapon, once per link."""
        if session.weapons_pushed:
            return
        session.weapons_pushed = True
        for name in self.world.definition.weapons3d:
            self._queue_weapon(session, name)
        self.send_flag_snapshot(session)

    def request_weapon(self, session: "Session3D", name: str) -> None:
        """Client line ``w <name>``: answered like the push, once per link."""
        if not self._queue_weapon(session, name):
            self.stats.weapon_requests_ignored += 1

    def _queue_weapon(self, session: "Session3D", name: str) -> bool:
        key = name.lower()
        if (key in session.weapons_sent or len(session.weapons_sent) >= MAX_WEAPONS_ANNOUNCED
                or key not in {w.lower() for w in self.world.definition.weapons3d}):
            return False
        session.weapons_sent.add(key)
        session.weapon_queue.append(key)
        self.stats.weapons += 1
        return True

    def pump(self, session: "Session3D", now: float) -> None:
        """Send queued weapons while the link's byte budgets allow (called once per tick)."""
        queue = session.weapon_queue
        link = session.link
        ledger = self.account_ledger(session.player.account_name)
        while queue and link.state is ServerLinkState.LINKED:
            key = queue[0]
            script = self._script(key)
            if script is None or not getattr(script, "bytecode", b""):
                queue.popleft()
                self.stats.weapons_skipped += 1
                logger.info("3D link for %s: weapon %s has no GS2 bytecode (GS1 only, or the compiler "
                            "is missing); not sent", session.player.account_name, key)
                continue
            size = len(script.bytecode)
            if size > MAX_PUSH_SCRIPT_BYTES or ledger.over_window(now, size):
                queue.popleft()
                self.stats.weapons_skipped += 1
                logger.info("3D link for %s: weapon %s (%d bytes) is over the push bounds; not sent",
                            session.player.account_name, key, size)
                continue
            if not ledger.bucket.has(now, size):
                return                   # later ticks refill the bucket
            try:
                add = textproto.build_addweapon(script.name, int(script.mod_time) & 0xFFFFFFFF)
                body = textproto.build_weaponscript(script.name, script.bytecode)
            except textproto.TextProtoError as exc:
                queue.popleft()
                self.stats.weapons_skipped += 1
                logger.info("3D link for %s: weapon %s cannot be sent: %s", session.player.account_name, key, exc)
                continue
            if not (link.send_message(add) and link.send_message(body)):
                # The first may have gone out; the client keys on the name, so a repeat is harmless.
                if session.weapon_retry_since is None:
                    session.weapon_retry_since = now
                if now - session.weapon_retry_since >= PUSH_RETRY_S:
                    session.weapon_retry_since = None
                    queue.popleft()
                    self.stats.weapons_skipped += 1
                    logger.info("3D link for %s: weapon %s dropped: the link queue stayed full",
                                session.player.account_name, key)
                return
            session.weapon_retry_since = None
            queue.popleft()
            ledger.spend(size)            # only now: a failed send leaves the budget alone
            self.stats.weapons_pushed += 1
            self.stats.push_bytes += size
            logger.info("3D link for %s: sent addweapon + weaponscript for %s (%d bytes)",
                        session.player.account_name, script.name, size)

    def _script(self, key: str) -> Any:
        manager = getattr(self.world.server, "gs2_manager", None)
        return manager.get_weapon(key) if manager is not None else None

    # -- server to client: flags and weapon-addressed text -----------------------------------

    def send_flag_snapshot(self, session: "Session3D") -> None:
        """The player's own flags and the public server flags, as ``set`` messages (bounded)."""
        player, server = session.player, self.world.server
        flags: List = [(n, v) for n, v in list((getattr(player, "flags", None) or {}).items())]
        is_public = getattr(server, "flag_is_public", None)
        for n, v in list((getattr(server, "server_flags", None) or {}).items()):
            if is_public is None or is_public(n):
                flags.append((self.readable_name(n), v))
        for n, v in flags[:MAX_FLAG_SNAPSHOT]:
            self.send_flag(session, n, v)

    @staticmethod
    def readable_name(name: str) -> str:
        if name.startswith(SERVER_FLAG_PREFIX):
            return SERVER_FLAG_READABLE + name[len(SERVER_FLAG_PREFIX):]
        return name

    def send_flag(self, session: "Session3D", name: str, value: Any) -> None:
        """``set`` (value given; ``True`` is a bare flag) or ``unset`` (``None``)."""
        try:
            if value is None:
                msg = textproto.build_unset(name)
            else:
                msg = textproto.build_set(name, None if value is True else str(value))
        except textproto.TextProtoError:
            self.stats.flags_mirror_refused += 1
            return
        if session.link.state is ServerLinkState.LINKED and session.link.send_message(msg):
            self.stats.flags_mirrored += 1
        else:
            self.stats.flags_mirror_refused += 1

    def send_trigger(self, session: "Session3D", target: str, kind: str, action: str, params: str) -> None:
        """One server trigger line (``t <target>,<kind>,<action>,<params>``) in an ``events`` message."""
        try:
            msg = textproto.build_server_events([textproto.ServerTriggerLine(target, kind, action, params)])
        except textproto.TextProtoError:
            self.stats.flags_mirror_refused += 1
            return
        if session.link.state is ServerLinkState.LINKED and session.link.send_message(msg):
            self.stats.texts_mirrored += 1
        else:
            self.stats.flags_mirror_refused += 1

    def send_weapon_text(self, session: "Session3D", fields: List[str]) -> None:
        """Server text for a weapon (the ``weapon, type, option, lines...`` fields of PLO_SERVERTEXT)
        as a message with s1 set. The data is the remaining fields gtokenized, as the TCP packet
        carries them (the text channel allows no newline, so they cannot be joined by one)."""
        from ..irc import gtokenize
        if len(fields) < 3 or not fields[0]:
            return
        try:
            msg = textproto.build_to_weapon(fields[0], fields[1], fields[2], gtokenize(list(fields[3:])))
        except textproto.TextProtoError:
            self.stats.flags_mirror_refused += 1
            return
        if session.link.state is ServerLinkState.LINKED and session.link.send_message(msg):
            self.stats.texts_mirrored += 1
