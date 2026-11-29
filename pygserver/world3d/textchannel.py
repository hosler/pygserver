"""The 3D client's text channel, server side.

The client sends one ``events`` message (s1 and s3 empty) whose lines are ``w <weapon>``,
``s <name>=<value>`` and ``t <action>`` (link-spec 2.8). Only that is accepted:

* ``s``: the TCP flag-set handler of the same player (PLI_FLAGSET), with its rules (protected
  ``clientr.``/``serverr.`` flags, ``server.`` flags, ``dontaddserverflags``);
* ``t``: the TCP trigger-action handler of the same player (PLI_TRIGGERACTION), the action text
  unchanged, at the player's 2D position;
* ``w``: a weapon the player already owns is announced on the channel (``addweapon``) once per
  link; anything else is ignored (the bytes a real client expects for ``weaponscript`` are not
  known yet, so none is sent).

So a UDP peer can do exactly what a TCP client of that account can, nothing more. Messages are
rate limited per link and bounded in size and line count; everything else is counted and dropped.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..protocol.packets import build_trigger_action_body

if TYPE_CHECKING:
    from .world3d import Session3D, World3D

logger = logging.getLogger(__name__)

MAX_TEXT_BYTES = 4096
MAX_LINES = 16
MAX_LINE_BYTES = 223
MAX_WEAPONS_ANNOUNCED = 256


@dataclass
class TextStats:
    messages: int = 0
    refused: int = 0          # wrong s1/s2/s3, too large, too many lines, over the rate
    flags: int = 0
    triggers: int = 0
    weapons: int = 0
    unknown_lines: int = 0


class TextChannel:
    def __init__(self, world: "World3D") -> None:
        self.world = world
        self.stats = TextStats()

    async def handle(self, session: "Session3D", msg: Any) -> None:
        self.stats.messages += 1
        now = self.world.clock()
        if (msg.s1 or msg.s3 or msg.s2 != "events" or len(msg.data) > MAX_TEXT_BYTES
                or not session.text_bucket.take(now)):
            self.stats.refused += 1
            return
        lines = msg.data.decode("latin-1").replace("\r", "").split("\n")
        lines = [ln for ln in lines if ln]
        if len(lines) > MAX_LINES:
            self.stats.refused += 1
            return
        for line in lines:
            player = session.player
            if (self.world.sessions.get(player.id) is not session or not getattr(player, "logged_in", False)
                    or not getattr(player, "connected", True)):
                return
            if len(line) > MAX_LINE_BYTES or len(line) < 3 or line[1] != " ":
                self.stats.unknown_lines += 1
                continue
            kind, rest = line[0], line[2:]
            if kind == "s" and rest.strip():
                self.stats.flags += 1
                # PLI_FLAGSET body: the flag text (handlers/chat.py _handle_flag_set).
                await player._handle_flag_set(rest.encode("latin-1", "replace"))
            elif kind == "t" and rest.strip():
                self.stats.triggers += 1
                x, y = (float(getattr(player, a, 0.0) or 0.0) for a in ("x", "y"))
                body = build_trigger_action_body(0, x if math.isfinite(x) else 0.0,
                                                 y if math.isfinite(y) else 0.0, rest)
                await player._handle_trigger_action(body)
            elif kind == "w" and rest.strip():
                self._weapon(session, rest.strip())
            else:
                self.stats.unknown_lines += 1

    def _weapon(self, session: "Session3D", name: str) -> None:
        key = name.lower()
        if key in session.weapons_sent or len(session.weapons_sent) >= MAX_WEAPONS_ANNOUNCED:
            return   # the real client repeats its request every few seconds
        has = getattr(session.player, "has_weapon", None)
        if has is None or not has(name):
            return
        session.weapons_sent.add(key)
        self.stats.weapons += 1
        session.link.send_text("", "addweapon", name, "")
