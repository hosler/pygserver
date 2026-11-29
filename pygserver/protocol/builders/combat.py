"""Packet construction helpers."""

import logging
from typing import Optional

from ..packet_codec import PacketBuilder
from ..constants import (
    PLO
)
from ..constants import BDMODE, BDPROP, LevelItemType, NPCBLOCKFLAG, NPCPROP, NPCVISFLAG, PLI, PLPERM, PLPROP, PLSTATUS  # noqa: F401  - kept: original import block (star-import consumers rely on it)
from ..packet_codec import PacketReader  # noqa: F401  - kept: original import block (star-import consumers rely on it)
from reborn_protocol.props import COLORS_NEWWORLD, NPC_PROPS, PLAYER_PROPS, StreamPolicy, encode_value, parse_prop_stream, preset_power_image, with_gif_fallback  # noqa: F401  - kept: original import block (star-import consumers rely on it)
from typing import Any, Dict, List, Tuple  # noqa: F401  - kept: original import block (star-import consumers rely on it)

logger = logging.getLogger(__name__)

def build_bomb_add(player_id: int, x: float, y: float, power: int, timer_ticks: int) -> bytes:
    """Build PLO_BOMBADD packet.

    Format: {GSHORT owner_id}{GCHAR x*2}{GCHAR y*2}{GCHAR power_flags}{GCHAR timer_ticks}
    FourPlay TClient.cpp:5430-5448 and GServer-v2 Level.cpp:2085.
    Bits 0-2 hold the type; bit 3 attributes damage to the player owner
    (TClient.cpp:1661-1680, 3571-3574). Relay ticks without a seconds conversion:
    TServerLevel.cpp:1116-1121 already subtracts five ticks at the sender.
    """
    builder = PacketBuilder().write_gchar(PLO.BOMBADD)
    builder.write_gshort(player_id)
    builder.write_gchar(int(x * 2))
    builder.write_gchar(int(y * 2))
    builder.write_gchar(int(power) & 0x0f)
    builder.write_gchar(timer_ticks)
    builder.write_newline()
    return builder.build()


def build_bomb_del(x: float, y: float) -> bytes:
    """Build PLO_BOMBDEL packet."""
    builder = PacketBuilder().write_gchar(PLO.BOMBDEL)
    builder.write_gchar(int(x * 2))
    builder.write_gchar(int(y * 2))
    builder.write_newline()
    return builder.build()


def build_arrow_add(player_id: int, x: float, y: float, flags: int,
                     sprite: int = 0, power: int = 1) -> bytes:
    """Build PLO_ARROWADD packet.

    Wire format (GServer-v2 PlayerClientPackets.cpp msgPLI_ARROWADD, which
    rebroadcasts the client's own payload verbatim after prefixing the
    sender's id):
        {GSHORT owner_id}{GCHAR x*2}{GCHAR y*2}{GCHAR flags}{GCHAR sprite}{GCHAR power}
    flags: bit0-1 direction, bit2 reflect, bit3 fromPlayer (see the same
    function's read side: dir = flags & 0b11, reflect = flags & 0b100,
    fromPlayer = flags & 0b1000). Previously this only wrote a bare
    direction and dropped sprite/power, corrupting the relay payload the
    client's parse_arrow_add() expects.
    """
    builder = PacketBuilder().write_gchar(PLO.ARROWADD)
    builder.write_gshort(player_id)
    builder.write_gchar(int(x * 2))
    builder.write_gchar(int(y * 2))
    builder.write_gchar(flags & 0xFF)
    builder.write_gchar(sprite)
    builder.write_gchar(power)
    builder.write_newline()
    return builder.build()


def build_explosion(player_id: int, x: float, y: float, radius: int, power: int) -> bytes:
    """Build {GSHORT owner_id}{GCHAR radius}{GCHAR x*2}{GCHAR y*2}{GCHAR power_flags}.

    FourPlay TClient.cpp:5461-5473; GServer-v2 Level.cpp:2211.
    Player-owned explosions carry bit 3; script explosions use owner 0.
    """
    builder = PacketBuilder().write_gchar(PLO.EXPLOSION)
    builder.write_gshort(player_id)
    builder.write_gchar(int(radius))
    builder.write_gchar(int(x * 2))
    builder.write_gchar(int(y * 2))
    builder.write_gchar(int(power) & 0x0f)
    builder.write_newline()
    return builder.build()


def build_hurt_player(attacker_id: int, hurt_dx: int, hurt_dy: int,
                      power: int, npc_id: int = 0) -> bytes:
    """Build PLO_HURTPLAYER packet.

    Format (GServer-v2 msgPLI_HURTPLAYER relay, PlayerClientPackets.cpp:811-829):
        [gshort attacker_id][gchar hurtdx][gchar hurtdy][gchar power][gint3 npc]
    `power` is the damage in half-hearts. attacker_id is the player dealing the
    damage (0 = environment). hurtdx/hurtdy go out as the reference's
    `>> (char)hurtdx` (PlayerClientPackets.cpp:845): a client byte of 0x20 or
    more round-trips, and a negative value is clamped to 223 like writeGChar.
    """
    builder = PacketBuilder().write_gchar(PLO.HURTPLAYER)
    builder.write_gshort(attacker_id)
    builder.write_gchar_signed(int(hurt_dx))
    builder.write_gchar_signed(int(hurt_dy))
    builder.write_gchar(int(power))
    builder.write_gint3(npc_id)
    builder.write_newline()
    return builder.build()


def build_hit_objects(source_id: int, power: int, x: float, y: float,
                       npc_id: Optional[int] = None) -> bytes:
    """Build PLO_HITOBJECTS packet (client hit-effect notification).

    Wire format (GServer-v2 msgPLI_HITOBJECTS relay / Server::hitObjectsAtPoint,
    PlayerClientPackets.cpp:1017-1044, Server.cpp:2247-2257):
        {GSHORT source_id}{GCHAR power}{GCHAR x*2}{GCHAR y*2}[{GINT3 npc_id}]
    source_id is the hitting player's id, or 0 when the hit was NPC-sourced
    (in which case npc_id is appended instead). `power` is already
    half-heart scaled (callers pass power*2, matching the C++ side which
    pre-scales before this call - see gs1_host._c_hitobjects).
    """
    builder = PacketBuilder().write_gchar(PLO.HITOBJECTS)
    builder.write_gshort(source_id)
    builder.write_gchar(int(power) & 0xFF)
    builder.write_gchar(int(x * 2))
    builder.write_gchar(int(y * 2))
    if npc_id is not None:
        builder.write_gint3(npc_id)
    builder.write_newline()
    return builder.build()


def build_fire_spy(player_id: int, length_power: int) -> bytes:
    """Build PLO_FIRESPY: {GSHORT owner}{GCHAR length << 3 | power}."""
    builder = PacketBuilder().write_gchar(PLO.FIRESPY)
    builder.write_gshort(player_id)
    builder.write_gchar(length_power)
    builder.write_newline()
    return builder.build()


def build_relay(packet_id: int, payload: bytes,
                player_id: Optional[int] = None) -> bytes:
    """A client packet relayed byte for byte: `{id}[{GSHORT player}]` then
    `<< (pPacket.text() + 1)`, the received payload after the packet id
    (PlayerClientPackets.cpp:244, 255, 268, 286, 308, 329, 396). `<<` copies
    a C string, so the relay ends at the first zero byte."""
    builder = PacketBuilder().write_gchar(packet_id)
    if player_id is not None:
        builder.write_gshort(player_id)
    builder.write_bytes(bytes(payload).split(b"\0", 1)[0])
    builder.write_newline()
    return builder.build()


def build_trigger_action_body(npc_id: int, x: float, y: float, action: str) -> bytes:
    """The body of a PLI_TRIGGERACTION as the server reads it (after the
    packet id): {GUINT3 npc id}{GCHAR x * 2}{GCHAR y * 2}{action}
    (msgPLI_TRIGGERACTION, PlayerClientPackets.cpp). Used to run a 3D
    client's text-channel trigger through the same TCP handler."""
    builder = PacketBuilder().write_gint3(max(0, int(npc_id)))
    for tiles in (x, y):
        builder.write_gchar(max(0, min(223, int(float(tiles) * 2))))
    builder.write_bytes(action.encode('latin-1', errors='replace'))
    return builder.build()


def build_throw_carried(player_id: int) -> bytes:
    """Build PLO_THROWCARRIED packet.

    Format (GServer-v2 msgPLI_THROWCARRIED, PlayerClientPackets.cpp:332-336):
        [gshort player_id] - no other payload; the client already knows what
    it was carrying and infers the throw. Confirmed against pyReborn's
    parse_throwcarried (pyReborn/pyreborn/packets.py), which reads only the
    owner id. Previously this also wrote x/y/direction, which would have
    desynced the client's parser had this ever been called.
    """
    builder = PacketBuilder().write_gchar(PLO.THROWCARRIED)
    builder.write_gshort(player_id)
    builder.write_newline()
    return builder.build()


def build_push_away(dx: float, dy: float) -> bytes:
    """Build PLO_PUSHAWAY packet (knockback)."""
    builder = PacketBuilder().write_gchar(PLO.PUSHAWAY)
    builder.write_gchar(int(dx * 2))
    builder.write_gchar(int(dy * 2))
    builder.write_newline()
    return builder.build()


# =============================================================================
# Item Packets
# =============================================================================

