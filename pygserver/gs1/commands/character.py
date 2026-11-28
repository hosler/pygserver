from __future__ import annotations

import logging
import time

from reborn_protocol.gs1.values import to_num, to_str

from ... import collision, npc_motion
from ...attachments import absolute_position
from ..host import (
    NPC_CHARPROP, PLAYER_CHARPROP, PLAYER_PROP_WIRE, PLPROP, _CLASSIC_COLOR_INDEX, _NPC_GATTRIB_PROPS, _PLAYER_GATTRIB_PROPS, _charprop_target,
)
from ..execution import _schedule
from .. import frame
from ...audience import GS1_EXPLOSION_PLAYERS, contains  # noqa: F401  - kept: original import block (star-import consumers rely on it)
from ..host import _CLASSIC_COLORS  # noqa: F401  - kept: original import block (star-import consumers rely on it)
import asyncio  # noqa: F401  - kept: original import block (star-import consumers rely on it)
import math  # noqa: F401  - kept: original import block (star-import consumers rely on it)
from reborn_protocol.coords import LEVEL_SIZE, level_index  # noqa: F401  - kept: original import block (star-import consumers rely on it)

logger = logging.getLogger(__name__)


def _c_setimg(self, a, npc, player, ctx):
    if npc is not None and a:
        npc.image = to_str(a[0])
        self._dirty(npc)

def _c_setimgpart(self, a, npc, player, ctx):
    # setimgpart filename,x,y,width,height — show only a sub-rect of the
    # sheet (GS1Commands.cpp:2228 fn_setimgpart sets NPCProp::IMAGE +
    # NPCProp::IMAGEPART). The rect flows to clients via
    # NPC.build_props_packet() -> build_npc_props() NPCPROP.IMAGEPART.
    if npc is None or len(a) < 5:
        return
    npc.image = to_str(a[0])
    npc.imagepart = (int(to_num(a[1])), int(to_num(a[2])),
                      int(to_num(a[3])), int(to_num(a[4])))
    self._dirty(npc)

def _c_setani(self, a, npc, player, ctx):
    if npc is not None and a:
        value = to_str(a[0])
        # NPC.cpp:1287-1300: setting the gani it already has is ignored when
        # that gani is loaded and CONTINUOUS (no resend, no restart).
        if value == npc.gani:
            gs2 = getattr(self.server, "gs2_manager", None) if self.server else None
            find = getattr(gs2, "find_loaded_gani", None)
            loaded = find(value.split(",", 1)[0]) if find is not None else None
            if loaded is not None and loaded.continuous:
                return
        npc.gani = value
        self._dirty(npc)

def _c_message(self, a, npc, player, ctx):
    if npc is not None:
        npc.message = to_str(a[0]) if a else ""
        self._dirty(npc)

def _c_hide(self, a, npc, player, ctx):
    if npc is not None:
        npc.visible = False
        self._dirty(npc)

def _c_show(self, a, npc, player, ctx):
    if npc is not None:
        npc.visible = True
        self._dirty(npc)

def _c_move(self, a, npc, player, ctx):
    # move dx,dy,time,options: queue a timed move (GS1Commands.cpp:1681-1694,
    # NPC::addMoveToQueue). The delta goes through toLocalPixelPosition, whose
    # int32 overload is `% 1024` (Extents.h:441-446), so a delta of 64 tiles
    # or more wraps. Missing time/options are 0 (the reference rejects any
    # argument count but four).
    if npc is None or len(a) < 2 or not hasattr(npc, "move_queue"):
        return
    delta = tuple(int(math.fmod(collision.tiles_to_pixels(to_num(value)), 1024))
                  for value in a[:2])
    duration = to_num(a[2]) if len(a) > 2 else 0.0
    options = to_num(a[3]) if len(a) > 3 else 0.0
    if not (math.isfinite(duration) and math.isfinite(options)):
        return
    npc_motion.queue_move(npc, self.server, delta, duration,
                          max(0, min(255, math.floor(options))))

def _c_setnick(self, a, npc, player, ctx):
    if npc is not None and a:
        npc.nickname = to_str(a[0])
        self._dirty(npc)

def _c_noplayeronwall(self, a, npc, player, ctx):
    # noplayeronwall; - onwall/onwall2 stop counting players as walls for
    # this NPC (GS1Commands.cpp:1698-1708, NPC::noPlayerOnWall).
    if npc is not None:
        npc.no_player_on_wall = True

def _floor_u16(value):
    """DoubleAsIntegralFloor<uint16_t>: floor, clamped into 0..65535."""
    try:
        return max(0, min(0xFFFF, math.floor(value)))
    except (OverflowError, ValueError):
        return 0


def _c_setshape(self, a, npc, player, ctx):
    # setshape type,width,height — type 1 is a fully-solid box; other type
    # values are unimplemented in the GServer-v2 C++ oracle too
    # (GS1Commands.cpp:2765 fn_setshape returns early unless type == 1).
    # npc.shape holds exact pixels like the reference (GS1Commands.cpp:2780:
    # DoubleAsIntegralFloor<uint16_t>, no tile rounding); collision.py's NPC
    # boxes and the npcs[].width/height getters are its readers. It is not a
    # wire prop.
    if npc is None or len(a) < 3:
        return
    if int(to_num(a[0])) != 1:
        return
    npc.shape = (_floor_u16(to_num(a[1])), _floor_u16(to_num(a[2])))

def _gattribs_of(obj):
    ga = getattr(obj, "gattribs", None)
    if ga is None:
        ga = {}
        obj.gattribs = ga
    return ga

def _resolve_color(val):
    """Colour value for a #C0-#C7 slot, matching the C++ engine
    (GS1MessageCodes.cpp COLORS write + GS1Visitor::getColorValueFromString):
    a STRING is looked up as a colour name (unknown name -> 0, white),
    a genuine NUMBER is used as a raw palette index. GS1 passes bare tokens as
    strings, so `setplayerprop #C0,red` -> 4 but `setplayerprop #C0,9` -> 0
    ("9" is not a colour name), where treating it as a raw index would give 9."""
    if isinstance(val, str):
        # getColorIdFromName (Character.h:727-735): classic, then HTML + 20,
        # case-insensitive, unknown 0 (37fff839).
        from ..host import color_id_from_name
        return color_id_from_name(val)
    return int(to_num(val)) & 0xFF

def _apply_charprop(obj, code, val, table):
    """Set the attr / color / gani-attribute an NPC setcharprop code maps to.
    Returns True if the code was recognized and applied."""
    target = _charprop_target(code, table)
    if target is None:
        return False
    if isinstance(target, tuple):
        kind, n = target
        if kind == "color":
            colors = getattr(obj, "colors", None)
            if isinstance(colors, list) and 0 <= n < len(colors):
                colors[n] = _resolve_color(val)
        elif kind == "gattrib" and 1 <= n <= len(_NPC_GATTRIB_PROPS):
            _gattribs_of(obj)[_NPC_GATTRIB_PROPS[n - 1]] = to_str(val)
        return True
    setattr(obj, target, to_str(val))
    return True

def _c_setcharprop(self, a, npc, player, ctx):
    # setcharprop <messagecode>, <value> — set the NPC's appearance/identity
    if npc is None or len(a) < 2:
        return
    if _apply_charprop(npc, to_str(a[0]), a[1], NPC_CHARPROP):
        self._dirty(npc)

def _c_setplayerprop(self, a, npc, player, ctx):
    if player is None or len(a) < 2:
        return
    target = _charprop_target(to_str(a[0]), PLAYER_CHARPROP)
    if target is None:
        return
    if isinstance(target, tuple):
        kind, n = target
        if kind == "color":  # set slot + queue the full COLORS prop
            colors = getattr(player, "colors", None)
            if isinstance(colors, list) and 0 <= n < len(colors):
                colors[n] = _resolve_color(a[1])
                if PLPROP is not None:
                    _queue_player_prop(player, PLPROP.COLORS, list(colors))
        elif kind == "gattrib" and 1 <= n <= len(_PLAYER_GATTRIB_PROPS):
            prop_id = _PLAYER_GATTRIB_PROPS[n - 1]
            _gattribs_of(player)[prop_id] = to_str(a[1])
            _queue_player_prop(player, prop_id, to_str(a[1]))
    elif target in PLAYER_PROP_WIRE:
        self._set_player_attr(player, target, a[1])  # sets + queues wire prop
    else:
        setattr(player, target, to_str(a[1]))  # e.g. sword/shield/horse image
    if hasattr(player, "mark_dirty"):
        player.mark_dirty()

def _c_addweapon(self, a, npc, player, ctx):
    # addweapon <name> — give the acting player a weapon and push it to client
    if player is None or not a:
        return
    name = to_str(a[0])
    if hasattr(player, "add_weapon"):
        player.add_weapon(name)
    # The GS2 manager owns weapons/*.txt whether or not the clientside half
    # compiled: a compiled one is announced by it (image + joined classes +
    # script header, then the client pulls the bytecode), an uncompiled one
    # goes out as a classic GS1-text weapon.
    gs2 = getattr(self.server, "gs2_manager", None)
    weapon = gs2.get_weapon(name) if gs2 is not None else None
    if weapon is None:
        return
    if weapon.bytecode:
        _schedule(gs2.announce_weapon(player, name))
        return
    if not hasattr(player, "send_raw"):
        return
    try:
        from ...protocol.packets import build_npc_weapon_add
        pkt = build_npc_weapon_add(weapon.name, weapon.image, weapon.clientside)
        _schedule(player.send_raw(pkt))
    except Exception:
        logger.debug("addweapon send failed for %s", name, exc_info=True)

def _c_triggeraction(self, a, npc, player, ctx):
    if self.server is None or len(a) < 3:
        return
    from ...gs2 import to_csv
    from ...protocol.packets import build_trigger_action
    x, y = to_num(a[0]), to_num(a[1])
    fields = [to_str(v) for v in a[2:]]
    action = to_csv(fields)
    level = getattr(npc, "level", None)
    npc_id = getattr(npc, "id", 0)
    # Whole-map tiles on a gmap name the segment the trigger lands in; the
    # wire carries the local position and goes to the players around it
    # (Server::sendTriggerAction, Server.cpp:2000-2008). No segment there:
    # nobody can stand on it, so only the server-side handlers run.
    placed = frame.segment_at(self.server, level, x, y) if level is not None else None
    if placed is not None:
        level, x, y = placed
    elif level is not None:
        x, y = frame.to_level(self.server, level, x, y)
        level = None

    async def _dispatch():
        # GServer-v2 GS1Commands.cpp:3635 targets only the source player for clientside.
        if fields[0] == "clientside":
            if player is not None:
                await player.send_raw(build_trigger_action(0, 0, 0, 0, action))
            return
        # Scripts the reference runs client-side (classic worlds' lobby NPCs:
        # `triggeraction 0,0,gr.addweapon,-validation;`) run on this server
        # instead, so their builtin gr.* actions must reach the same
        # dispatcher PLI_TRIGGERACTION uses (handlers/chat.py).
        try:
            from ...trigger_commands import dispatch_trigger_command
        except ImportError:  # pragma: no cover - packaging guard
            dispatch_trigger_command = None
        if (player is not None and dispatch_trigger_command is not None
                and getattr(self.server, "config", None) is not None):
            if await dispatch_trigger_command(self.server, player, action):
                return
        handler = getattr(self.server, "handle_trigger_action", None)
        if handler is not None:
            carrier = action if fields[0] in ("serverside", "servernpc") else "gs1," + action
            if await handler(player, x, y, carrier, from_script=True):
                return
        manager = getattr(self.server, "npc_manager", None)
        if manager is not None and level is not None:
            await manager.fire_trigger_at(level, x, y, action, player, npc)
            cast = (getattr(self.server, "broadcast_nearby", None)
                    or self.server.broadcast_to_level)
            await cast(level.name, build_trigger_action(0, npc_id, x, y, action))

    _schedule(_dispatch())

def _spawn_npc(self, image, script, x, y, ctx):
    lvl = self._level_of(ctx)
    nm = getattr(self.server, "npc_manager", None) if self.server is not None else None
    if lvl is None or nm is None or not hasattr(nm, "create_npc"):
        return None
    # Whole-map tiles on a gmap: the NPC goes into the segment the position
    # names (Server::addNPC, Server.cpp:1485-1502; NPCServer.cpp:400-416 for
    # putnpc2); a position on no segment creates nothing (frame.py).
    placed = frame.segment_at(self.server, lvl, to_num(x), to_num(y))
    if placed is None:
        return None
    lvl, x, y = placed
    npc = nm.create_npc(level=lvl, x=x, y=y)
    if image:
        npc.image = to_str(image)
    if script:
        nm.attach_gs1(npc, to_str(script))
    self._dirty(npc)
    cast = (getattr(self.server, "broadcast_nearby", None)
            or getattr(self.server, "broadcast_to_level", None))
    if cast is not None:
        _schedule(cast(lvl.name, npc.build_props_packet()))
    return npc

def _c_putnpc(self, a, npc, player, ctx):
    # putnpc image,script,x,y — create a level NPC
    if len(a) < 4:
        return
    _spawn_npc(self, a[0], a[1], a[2], a[3], ctx)

def _c_putnpc2(self, a, npc, player, ctx):
    # putnpc2 x,y,script — create a level NPC running the inline script
    if len(a) < 3:
        return
    _spawn_npc(self, "", a[2], a[0], a[1], ctx)

def _c_sethead(self, a, npc, player, ctx):
    if player is not None and a:
        self._set_player_attr(player, "head_image", a[0])  # wired HEADIMAGE

def _c_setbody(self, a, npc, player, ctx):
    if player is not None and a:
        self._set_player_attr(player, "body_image", a[0])  # wired BODYIMAGE

def _c_setsword(self, a, npc, player, ctx):
    # setsword image,power — acting player's sword image + power
    if player is None or not a:
        return
    img = to_str(a[0])
    power = int(to_num(a[1])) if len(a) > 1 else int(to_num(getattr(player, "sword_power", 0)))
    player.sword_image = img
    player.sword_power = power
    if PLPROP is not None:
        _queue_player_prop(player, PLPROP.SWORDPOWER, (power, img))

def _c_setshield(self, a, npc, player, ctx):
    # setshield image,power — acting player's shield image + power
    if player is None or not a:
        return
    img = to_str(a[0])
    power = int(to_num(a[1])) if len(a) > 1 else int(to_num(getattr(player, "shield_power", 0)))
    player.shield_image = img
    player.shield_power = power
    if PLPROP is not None:
        _queue_player_prop(player, PLPROP.SHIELDPOWER, (power, img))

def _c_setgender(self, a, npc, player, ctx):
    if player is not None and a:
        try:
            player.gender = int(to_num(a[0]))
        except Exception:
            pass

def _c_showcharacter(self, a, npc, player, ctx):
    if npc is None:
        return
    npc.image = "#c#"
    npc.shape = (0, 0)
    self._dirty(npc)

def _c_destroy(self, a, npc, player, ctx):
    # destroy — the NPC deletes itself from the level
    if npc is None or self.server is None:
        return
    nm = getattr(self.server, "npc_manager", None)
    if nm is not None and hasattr(nm, "destroy_npc"):
        _schedule(nm.destroy_npc(npc))

def _set_player_color(player, slot, value):
    """Set one of the acting player's 5 color slots and queue the COLORS prop."""
    colors = getattr(player, "colors", None)
    if not isinstance(colors, list) or not (0 <= slot < len(colors)):
        return
    colors[slot] = int(to_num(value)) & 0xFF
    if PLPROP is not None:
        _queue_player_prop(player, PLPROP.COLORS, list(colors))
    if hasattr(player, "mark_dirty"):
        player.mark_dirty()

def _make_color_cmd(slot):
    def handler(self, a, npc, player, ctx):
        if player is not None and a:
            _set_player_color(player, slot, a[0])
    return handler

_c_setskincolor = _make_color_cmd(0)
_c_setcoatcolor = _make_color_cmd(1)
_c_setsleevecolor = _make_color_cmd(2)
_c_setshoecolor = _make_color_cmd(3)
_c_setbeltcolor = _make_color_cmd(4)


def _c_puthorse(self, a, npc, player, ctx):
    # puthorse imagefile,x,y — drop a horse on the level (bushes=2, dir=0)
    if self.server is None or len(a) < 3:
        return
    hm = getattr(self.server, "horse_manager", None)
    lvl = self._level_of(ctx)
    if hm is None or lvl is None or not hasattr(hm, "add_horse"):
        return
    # Whole-map tiles on a gmap (fn_puthorse, GS1Commands.cpp:1776-1795).
    placed = frame.segment_at(self.server, lvl, to_num(a[1]), to_num(a[2]))
    if placed is None:
        return
    lvl, x, y = placed
    _schedule(hm.add_horse(lvl, x, y,
                           direction=0, bushes=2, image=to_str(a[0])))

def _c_takehorse(self, a, npc, player, ctx):
    # takehorse index — mount the level horse at <index> onto this NPC
    if npc is None or self.server is None or not a:
        return
    hm = getattr(self.server, "horse_manager", None)
    lvl = self._level_of(ctx)
    if hm is None or lvl is None or not hasattr(hm, "get_horses_on_level"):
        return
    horses = hm.get_horses_on_level(lvl.name)
    idx = int(to_num(a[0]))
    if 0 <= idx < len(horses):
        horse = horses[idx]
        npc.horse_image = getattr(horse, "image", "")
        self._dirty(npc)
        _schedule(hm.remove_horse(lvl.name, horse.id))

def _c_setplayerdir(self, a, npc, player, ctx):
    if player is None or not a:
        return
    d = int(to_num(a[0])) & 3
    player.direction = d
    if PLPROP is not None:
        _queue_player_prop(player, PLPROP.DIRECTION, d)

def _c_enableweapons(self, a, npc, player, ctx):
    if player is not None:
        try:
            player.weapons_disabled = False
        except Exception:
            pass

def _c_disableweapons(self, a, npc, player, ctx):
    if player is not None:
        try:
            player.weapons_disabled = True
        except Exception:
            pass

def _c_setchargender(self, a, npc, player, ctx):
    if npc is not None and a:
        try:
            npc.gender = int(to_num(a[0]))
        except Exception:
            pass

def _c_carryobject(self, a, npc, player, ctx):
    if npc is not None:
        npc.gani = "carrystill"
        self._dirty(npc)

def _c_throwcarry(self, a, npc, player, ctx):
    if npc is not None and to_str(getattr(npc, "gani", "")).startswith("carry"):
        npc.gani = "idle"
        self._dirty(npc)

def _make_blockflag_cmd(bit, on):
    def handler(self, a, npc, player, ctx):
        if npc is not None:
            bf = int(getattr(npc, "block_flags", 0) or 0)
            nf = (bf | bit) if on else (bf & ~bit)
            if nf != bf:
                npc.block_flags = nf
                self._dirty(npc)
    return handler

# NPCBlockFlags: NOBLOCK=1, CANBECARRIED=2, CANBEPULLED=4, CANBEPUSHED=8
# dontblock/blockagain toggle NOBLOCK on the wire BLOCKFLAGS prop
# (GS1Commands.cpp fn_dontblock/fn_blockagain); clients gate NPC collision on it.
_c_dontblock = _make_blockflag_cmd(0x01, True)
_c_blockagain = _make_blockflag_cmd(0x01, False)
_c_canbecarried = _make_blockflag_cmd(0x02, True)
_c_cannotbecarried = _make_blockflag_cmd(0x02, False)
_c_canbepulled = _make_blockflag_cmd(0x04, True)
_c_cannotbepulled = _make_blockflag_cmd(0x04, False)
_c_canbepushed = _make_blockflag_cmd(0x08, True)
_c_cannotbepushed = _make_blockflag_cmd(0x08, False)


def _c_takeplayercarry(self, a, npc, player, ctx):
    # force the player to drop a carried object (PLO_THROWCARRIED)
    if player is None or self.server is None or not hasattr(self.server, "broadcast_to_level"):
        return
    lvl = getattr(player, "level", None)
    if lvl is None:
        return
    try:
        from ...protocol.packets import PacketBuilder
        from ...protocol.constants import PLO
        pkt = (PacketBuilder().write_gchar(PLO.THROWCARRIED)
               .write_gshort(getattr(player, "id", 0)).write_newline().build())
        _schedule(self.server.broadcast_to_level(lvl.name, pkt))
    except Exception:
        logger.debug("takeplayercarry failed", exc_info=True)

def _c_sendtorc(self, a, npc, player, ctx):
    message = to_str(a[0]) if a else ""
    rc_manager = getattr(self.server, "rc_manager", None) if self.server else None
    if rc_manager is not None and hasattr(rc_manager, "process_chat"):
        # Eval scratch NPCs retain their owning control session so bridge
        # output follows the shared chat path and reaches its caller.
        session = getattr(npc, "_rc_session", None)
        _schedule(rc_manager.process_chat(message, session))

def _queue_player_prop(player, prop_id, value):
    dirty = getattr(player, "_gs1_dirty_props", None)
    if dirty is None:
        dirty = {}
        player._gs1_dirty_props = dirty
    dirty[prop_id] = value

def _c_freezeplayer(self, a, npc, player, ctx):
    # freezeplayer/freezeplayer2 - GServer-v2 PlayerClient::freezePlayer()
    # sends a bare PLO_FREEZEPLAYER2 packet (PlayerClient.cpp:1700-1703).
    if player is None:
        return
    try:
        player.is_frozen = True
        player._gs1_freeze_until = (
            time.monotonic() + max(0.0, to_num(a[0])) if a else None
        )
    except Exception:
        pass
    if hasattr(player, "send_raw"):
        from ...protocol.packets import build_freeze_player
        _schedule(player.send_raw(build_freeze_player()))

def _c_unfreezeplayer(self, a, npc, player, ctx):
    # unfreezeplayer/unfreezeplayer2 - GServer-v2 PlayerClient::unfreezePlayer()
    # sends a bare PLO_UNFREEZEPLAYER packet (PlayerClient.cpp:1705-1708).
    if player is None:
        return
    try:
        player.is_frozen = False
        player._gs1_freeze_until = None
    except Exception:
        pass
    if hasattr(player, "send_raw"):
        from ...protocol.packets import build_unfreeze_player
        _schedule(player.send_raw(build_unfreeze_player()))

def _c_say2(self, a, npc, player, ctx):
    # say2 <raw text> - GServer-v2 PlayerClient::sendSignMessage() sends
    # PLO_SAY2 with the translated text (PlayerClient.cpp:1717-1721). This is
    # the RPG-style textbox/sign message sent directly to the triggering
    # player, distinct from `message`/`say` which just set the NPC's chat
    # bubble (NPCPROP #c) for everyone on the level to see.
    if player is None or not hasattr(player, "send_raw"):
        return
    text = to_str(a[0]) if a else ""
    from ...protocol.packets import build_say2
    _schedule(player.send_raw(build_say2(text)))

def _c_setlevel2(self, a, npc, player, ctx):
    # warp the acting player to level,x,y (doors/teleports)
    if player is None or not a or not hasattr(player, "warp"):
        return
    lvl = to_str(a[0])
    x = to_num(a[1]) if len(a) > 1 else absolute_position(player)[0]
    y = to_num(a[2]) if len(a) > 2 else absolute_position(player)[1]
    _schedule(player.warp(lvl, x, y))

def _c_setlevel(self, a, npc, player, ctx):
    if player is None or not a or not hasattr(player, "warp"):
        return
    _schedule(player.warp(to_str(a[0]), *absolute_position(player)))

def _c_noop(self, a, npc, player, ctx):
    pass

_COMMANDS = {
    'setimg': _c_setimg,
    'setgif': _c_setimg,
    'seticon': _c_noop,
    'setimgpart': _c_setimgpart,
    'setani': _c_setani,
    'setcharani': _c_setani,
    'message': _c_message,
    'say2': _c_say2,
    'say': _c_message,
    'hide': _c_hide,
    'show': _c_show,
    'hidelocal': _c_hide,
    'showlocal': _c_show,
    'move': _c_move,
    'setlevel2': _c_setlevel2,
    'setlevel': _c_setlevel,
    'setcharprop': _c_setcharprop,
    'setplayerprop': _c_setplayerprop,
    'addweapon': _c_addweapon,
    'triggeraction': _c_triggeraction,
    'putnpc': _c_putnpc,
    'putnpc2': _c_putnpc2,
    'puthorse': _c_puthorse,
    'takehorse': _c_takehorse,
    'destroy': _c_destroy,
    'sethead': _c_sethead,
    'setbody': _c_setbody,
    'setsword': _c_setsword,
    'setshield': _c_setshield,
    'setgender': _c_setgender,
    'showcharacter': _c_showcharacter,
    'setskincolor': _c_setskincolor,
    'setcoatcolor': _c_setcoatcolor,
    'setsleevecolor': _c_setsleevecolor,
    'setshoecolor': _c_setshoecolor,
    'setbeltcolor': _c_setbeltcolor,
    'freezeplayer': _c_freezeplayer,
    'freezeplayer2': _c_freezeplayer,
    'unfreezeplayer': _c_unfreezeplayer,
    'setplayerdir': _c_setplayerdir,
    'setchargender': _c_setchargender,
    'enableweapons': _c_enableweapons,
    'disableweapons': _c_disableweapons,
    'carryobject': _c_carryobject,
    'throwcarry': _c_throwcarry,
    'takeplayercarry': _c_takeplayercarry,
    'dontblock': _c_dontblock,
    'noplayeronwall': _c_noplayeronwall,
    'blockagain': _c_blockagain,
    'canbecarried': _c_canbecarried,
    'cannotbecarried': _c_cannotbecarried,
    'canbepulled': _c_canbepulled,
    'cannotbepulled': _c_cannotbepulled,
    'canbepushed': _c_canbepushed,
    'cannotbepushed': _c_cannotbepushed,
    'sendtorc': _c_sendtorc,
    'setshape': _c_setshape,
}
