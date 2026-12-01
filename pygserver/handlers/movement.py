"""Warps, player property updates and adjacent-level preloading."""

import logging
import time

from reborn_protocol import PLSTATUS

from ..attachments import absolute_position, set_attachment
from ..audience import SEND_TO_ALL_PROPS
from ..link_sign_touch import run_touches, touches_for_props
from ..protocol.colors import normalize_colors
from ..protocol.constants import GRALATS_MAX, PLI, PLPROP, PLPROP_GRALATS2
from ..protocol.parsers import read_level_warp_axis
from ..protocol.packets import (
    build_warp_failed,
    PacketReader,
    build_other_player_props,
    parse_player_props,
)
from ..text_safety import sanitize_value, strip_control_chars
from .registry import handles

logger = logging.getLogger(__name__)

# Props relayed to the rest of the level, and the Player attribute each is read
# back from after being applied above. Position, chat and gear are relayed
# separately: position because classic X/Y and hi-res X2/Y2 both normalize onto
# self.x/self.y, chat because only a CHANGED value goes out, and gear because it
# is relayed as a (power, image) pair.
_RELAYED_PROPS = {
    PLPROP.CARRYSPRITE: 'carrysprite',
    PLPROP.CARRYNPC: 'npc_id',
    PLPROP.DIRECTION: 'direction',
    PLPROP.SPRITE: 'sprite',
    PLPROP.GANI: 'gani',
    PLPROP.HEADIMAGE: 'head_image',
    PLPROP.BODYIMAGE: 'body_image',
    PLPROP.COLORS: 'colors',
}


def resolve_nickname(account_name: str, requested: str) -> str:
    """Player::setNick for a client request (Player.cpp:891-960).

    A guild suffix needs the guild manager / list server to verify it, which
    this server has neither of, so it falls through to the unverified outcome:
    the suffix is dropped.
    """
    desired = strip_control_chars(requested).strip()
    guild_start = desired.find('(')
    nick = desired if guild_start < 0 else desired[:guild_start]
    if nick.startswith('*'):
        nick = nick[1:]
    nick = nick.strip() or 'unknown'
    return ('*' if nick == account_name else '') + nick


class MovementHandlers:
    """Mixin: PLI_LEVELWARP/LEVELWARPMOD/PLAYERPROPS/ADJACENTLEVEL."""

    @staticmethod
    def _read_warp(reader: PacketReader):
        """x and y in half tiles, then the level name (the rest), as
        msgPLI_LEVELWARP reads them (PlayerClientPackets.cpp:59-60)."""
        x = read_level_warp_axis(reader)
        y = read_level_warp_axis(reader)
        level_name = reader.remaining().decode('latin-1', errors='replace').strip()
        return x, y, level_name

    @handles(PLI.LEVELWARP)
    async def _handle_level_warp(self, data: bytes):
        """PLI_LEVELWARP: no cached time, so a level the player has left this
        session keeps its board (PlayerClientPackets.cpp:54)."""
        x, y, level_name = self._read_warp(PacketReader(data))
        if level_name and not await self._presence_warp_refused(level_name):
            await self.client_warp(level_name, x, y, None)

    @handles(PLI.LEVELWARPMOD)
    async def _handle_level_warp_mod(self, data: bytes):
        """PLI_LEVELWARPMOD: a GUInt5 mod time of the client's cached copy,
        then the PLI_LEVELWARP body (PlayerClientPackets.cpp:56-57)."""
        reader = PacketReader(data)
        cached_time = reader.read_gint5()
        x, y, level_name = self._read_warp(reader)
        if level_name and not await self._presence_warp_refused(level_name):
            await self.client_warp(level_name, x, y, cached_time)

    async def _presence_warp_refused(self, level_name: str) -> bool:
        """Cross-play: a 3D presence's own client may not warp it inside the 3D
        window (world3d/bridge.py); it gets PLO_WARPFAILED, as for any refused
        client warp (PlayerClientPackets.cpp:63-67)."""
        bridge = getattr(self.server, 'bridge3d', None)
        if bridge is None or not bridge.refuses_client_warp(self, level_name):
            return False
        await self.send_raw(build_warp_failed(level_name))
        return True

    @handles(PLI.PLAYERPROPS)
    async def _handle_player_props(self, data: bytes, from_bridge: bool = False):
        """Handle PLI_PLAYERPROPS packet: the one place a client's prop update
        is applied and relayed. The 3D bridge (world3d/bridge.py) moves a
        linked player's 2D body by handing this same handler the packet body a
        2D client would send."""
        # Choke point for every client-settable string prop (nickname, chat,
        # gani, head/body/sword/shield image, ...): control characters are
        # stripped once here, before anything is stored, relayed or saved.
        props = {key: sanitize_value(value)
                 for key, value in parse_player_props(data).items()}
        presence = getattr(self, 'presence_3d', None)
        if presence is not None and not from_bridge:
            # The 3D bridge is the only mover of a presence's body: its own
            # TCP client's position, direction and animation props drop.
            for key in presence.bridge_props:
                props.pop(key, None)
        await MovementHandlers._apply_client_props(self, props)
        # Cross-play (world3dcrosssee): the bridge exists only with that option
        # on, so a 2D server pays one attribute read per packet here.
        bridge = getattr(self.server, 'bridge3d', None)
        if bridge is not None:
            bridge.player_changed(self)

    async def _apply_client_props(self, props: dict):
        # A linked 3D player is a presence in the 2D world (world3d/bridge.py
        # PresenceRules): None for every 2D client.
        presence = getattr(self, 'presence_3d', None)
        triggers = presence is None or presence.npc_events
        pending_revive = getattr(self, 'pending_revive', None)

        # Capture the last absolute position before replacing any wire axes.
        absolute_position(self)
        # Server-side sign and link tests read the state before this packet
        # is applied (PlayerProps.cpp:466-546, 1080-1115).
        touches = (touches_for_props(self, props)
                   if self.level and (presence is None or presence.links_and_signs)
                   else [])
        touch_props = dict(props)       # Touch.prop_index counts in this order
        if PLPROP.ATTACHNPC in props:
            kind, npc_id = props[PLPROP.ATTACHNPC]
            if npc_id <= 0 or kind == 0:
                set_attachment(self, props[PLPROP.ATTACHNPC])
            else:
                props.pop(PLPROP.ATTACHNPC)

        # Store NPC-relative axes while attached, level-local axes otherwise.
        if PLPROP.X2 in props:
            self.x = props[PLPROP.X2]
        elif PLPROP.X in props:
            self.x = props[PLPROP.X] / 2.0

        if PLPROP.Y2 in props:
            self.y = props[PLPROP.Y2]
        elif PLPROP.Y in props:
            self.y = props[PLPROP.Y] / 2.0
        absolute_position(self)

        # Crossing gmap cells: the client reports its new cell with
        # GMAPLEVELX/Y and sends no warp for a level of its map (FourPlay
        # TClient.cpp:1354-1356); the server records the cell left
        # (level_entry.gmap_hop) and sends the new cell's dynamic data when
        # the client's PLI_ENTERLEVEL arrives.
        map_axes = [(prop, value) for prop, value in props.items()
                    if prop in (PLPROP.GMAPLEVELX, PLPROP.GMAPLEVELY)]
        if map_axes and self.level:
            await self.apply_client_map_position(map_axes)
            absolute_position(self)

        # PlayerProps.cpp:495-511: Z (tiles) then Z2 (pixels), unless locked.
        z_changed = False
        z_reverted = False
        if PLPROP.Z in props or PLPROP.Z2 in props:
            if getattr(self.server.config, 'lockplayerz', False):
                z_reverted = True
            else:
                if PLPROP.Z in props:
                    self.z = float(props[PLPROP.Z])
                if PLPROP.Z2 in props:
                    self.z = props[PLPROP.Z2]
                z_changed = True
                # PlayerProps.cpp:507-510: a height update un-pauses the
                # player and counts as movement.
                self.client_status = (getattr(self, 'client_status', 0)
                                      & ~PLSTATUS.PAUSED)
                self.last_movement_time = time.time()

        # PlayerProps.cpp:180-203: an unchanged nickname is ignored; a changed
        # one is normalised, echoed back to the sender if altered, and sent on.
        nickname_changed = False
        nickname_adjusted = False
        if PLPROP.NICKNAME in props and props[PLPROP.NICKNAME] != self.nickname:
            requested = props[PLPROP.NICKNAME]
            self.nickname = resolve_nickname(self.account_name, requested)
            nickname_adjusted = self.nickname != requested
            nickname_changed = True

        # PlayerProps.cpp:991-1003: an unchanged status is ignored; a changed
        # one is stored and, once the player is loaded, sent to everyone.
        status_changed = (PLPROP.PSTATUSMSG in props
                          and props[PLPROP.PSTATUSMSG] != self.status_msg)
        if status_changed:
            self.status_msg = props[PLPROP.PSTATUSMSG]

        if PLPROP.DIRECTION in props:
            self.direction = props[PLPROP.DIRECTION]

        if PLPROP.SPRITE in props:
            self.sprite = props[PLPROP.SPRITE]

        if PLPROP.CARRYSPRITE in props:
            self.carrysprite = props[PLPROP.CARRYSPRITE]

        carry_reverted = False
        if PLPROP.CARRYNPC in props and props[PLPROP.CARRYNPC] == self.npc_id:
            props.pop(PLPROP.CARRYNPC)      # unchanged: ignored (:664)
        if PLPROP.CARRYNPC in props:
            if (self.level is not None
                    and self.server.world.get_gmap_for_level(self.level.name)):
                # PlayerProps.cpp:661-675: no carrying on a gmap, the change
                # is reverted and the old value goes back to the sender only
                # (SETPROP_RETURN_REVERT, :149-171).
                carry_reverted = True
                props.pop(PLPROP.CARRYNPC)
            else:
                # 0 means the carried NPC was released, so a stale id must
                # not survive a drop-without-throw.
                self.npc_id = props[PLPROP.CARRYNPC]

        if PLPROP.GANI in props:
            self.gani = props[PLPROP.GANI]
            npc_manager = getattr(self.server, 'npc_manager', None)
            if npc_manager is not None and self.level and triggers:
                await npc_manager.on_player_gani(self)

        # Local level chat (PLPROP_CURCHAT, sent by Client.send_level_chat via
        # PLI_PLAYERPROPS) fires the GS1 "playerchats" NPC event, e.g. the
        # qa_tier3.nw fixture's unfreezeplayer-on-chat handler. An empty value
        # is a real update (the client clearing its chat bubble), so it must
        # reach self.chat and the relay below; only an unchanged value is
        # dropped, which is also how the reference server guards the event
        # (GServer-v2 PlayerProps.cpp:354-356 `chatChanged`).
        chat_changed = PLPROP.CURCHAT in props and props[PLPROP.CURCHAT] != self.chat
        if chat_changed:
            self.chat = props[PLPROP.CURCHAT]
            if self.level and triggers and getattr(self.server, 'npc_manager', None):
                await self.server.npc_manager.on_player_chats(self, self.chat)

        # Appearance updates
        if PLPROP.HEADIMAGE in props:
            self.head_image = props[PLPROP.HEADIMAGE]
        if PLPROP.BODYIMAGE in props:
            self.body_image = props[PLPROP.BODYIMAGE]
        if PLPROP.COLORS in props:
            # Body colour slots. The parser read colors_wire_width() values
            # (5, or 8 under servermode newworld); the reference replaces the
            # whole stored 8-slot array with the freshly deserialised one, so
            # the slots the wire did not carry become 0 (PlayerProps.cpp:453-460,
            # PlayerProps.cpp:1191-1192, PropertySerializers.h:730-806).
            self.colors = normalize_colors(props[PLPROP.COLORS])

        # Gear. SWORDPOWER/SHIELDPOWER carry a power and an image name in one
        # property; both were parsed and then dropped, so a mid-session sword or
        # shield change never reached the server state or any other client.
        # The power is clamped HERE rather than in the parser, mirroring
        # Player::setProp (PlayerProps.cpp:266-290): the wire form has to stay
        # faithful for the rest of the packet to stay aligned, but a client is
        # free to claim any power in it.
        config = self.server.config
        if PLPROP.SWORDPOWER in props:
            self.sword_power = config.apply_sword_power(props[PLPROP.SWORDPOWER])
            if props.get('sword_image'):
                self.sword_image = props['sword_image']
        if PLPROP.SHIELDPOWER in props:
            self.shield_power = config.apply_shield_power(props[PLPROP.SHIELDPOWER])
            if props.get('shield_image'):
                self.shield_image = props['shield_image']

        # Health: the client is authoritative for its own damage (e.g. baddies it
        # drives as leader), reporting new hearts via CURPOWER (= hearts * 2). A
        # transition to <= 0 means the player died, so kick off the death/respawn
        # flow once (it would otherwise never fire for client-side damage).
        if PLPROP.CURPOWER in props:
            new_hearts = props[PLPROP.CURPOWER] / 2.0
            was_alive = self.hearts > 0
            old_hearts = self.hearts
            self.hearts = new_hearts
            # A decrease queues `playerhurt` (PlayerProps.cpp:242); an
            # unchanged value is ignored (:228) and a rise queues nothing.
            if new_hearts < old_hearts and hasattr(self.server, 'combat_manager'):
                await self.server.combat_manager.fire_player_hurt(self)
            if new_hearts <= 0 and was_alive and hasattr(self.server, 'combat_manager'):
                await self.server.combat_manager.handle_player_death(self)

        if PLPROP.STATUS in props:
            old_status = getattr(self, 'client_status', 0)
            self.client_status = props[PLPROP.STATUS]
            if pending_revive and not self.client_status & PLSTATUS.DEAD:
                await self.server.combat_manager.revive_player(self)
            # PlayerProps.cpp:553: an unchanged status is ignored. Dying is the
            # not-DEAD -> DEAD transition of this prop (:574), not hearts at 0.
            if (self.client_status != old_status
                    and not old_status & PLSTATUS.DEAD
                    and self.client_status & PLSTATUS.DEAD
                    and getattr(self.server, 'combat_manager', None) is not None):
                await self.server.combat_manager.handle_status_death(self)

        # Relay the parts of the update other players can see.
        global_props = {}
        if self.level:
            broadcast_props = {}
            # Position: clients may send classic X/Y (15/16, half-tiles) OR
            # X2/Y2 (78/79) - keying the relay on X2/Y2 alone silently
            # dropped every movement update from classic-prop senders, so
            # other players saw them frozen at their spawn position. Relay
            # as X2/Y2 (self.x/y were normalized above) whichever arrived.
            # Preserve NPC-relative offsets verbatim while attached.
            if PLPROP.X in props or PLPROP.X2 in props:
                broadcast_props[PLPROP.X2] = self.x
            if PLPROP.Y in props or PLPROP.Y2 in props:
                broadcast_props[PLPROP.Y2] = self.y
            if PLPROP.ATTACHNPC in props:
                broadcast_props[PLPROP.ATTACHNPC] = props[PLPROP.ATTACHNPC]
            position_changed = (
                PLPROP.X in props or PLPROP.X2 in props
                or PLPROP.Y in props or PLPROP.Y2 in props
            )
            if position_changed:
                gmap_info = self.server.world.get_gmap_for_level(self.level.name)
                if gmap_info:
                    broadcast_props[PLPROP.GMAPLEVELX] = gmap_info[1]
                    broadcast_props[PLPROP.GMAPLEVELY] = gmap_info[2]
            for prop_id, attr in _RELAYED_PROPS.items():
                if prop_id in props:
                    broadcast_props[prop_id] = getattr(self, attr)
            if chat_changed:
                broadcast_props[PLPROP.CURCHAT] = self.chat
            if z_changed:
                broadcast_props[PLPROP.Z] = int(self.z)
                broadcast_props[PLPROP.Z2] = self.z
            # Gear goes out as the (power, image) pair so the image name is on
            # the wire; a bare power would only tell the other client which
            # preset sprite to guess at.
            if PLPROP.SWORDPOWER in props:
                broadcast_props[PLPROP.SWORDPOWER] = (self.sword_power, self.sword_image)
            if PLPROP.SHIELDPOWER in props:
                broadcast_props[PLPROP.SHIELDPOWER] = (self.shield_power, self.shield_image)

            # The sendToAll props (head here; nickname is sent below) go to
            # everyone, not the 3x3 (PlayerProps.cpp:419).
            for prop_id in SEND_TO_ALL_PROPS:
                if prop_id in broadcast_props:
                    global_props[prop_id] = broadcast_props.pop(prop_id)

            if broadcast_props:
                packet = build_other_player_props(self.id, broadcast_props)
                # Live player props reach the 3x3 around the player, the
                # players that got its join (PlayerProps.cpp:1244).
                await self.server.broadcast_nearby(
                    self.level.name, packet, exclude={self.id}
                )

        # A changed nickname goes to every player on the server, not just the
        # level (SetResults::sendToAll, PlayerProps.cpp:203).
        if nickname_changed:
            global_props[PLPROP.NICKNAME] = self.nickname
        if status_changed and self.account_loaded:
            global_props[PLPROP.PSTATUSMSG] = self.status_msg
        if global_props:
            await self.server.broadcast_to_all(
                build_other_player_props(self.id, global_props),
                exclude={self.id})

        touch_taken = False
        if self.level and touches:
            # testForTouch: signs, then links, before the NPC touch
            # (PlayerClient.cpp:1775-1790).
            touch_taken = await run_touches(self, touches, touch_props)
        if self.level and not touch_taken and triggers:
            # Fire GS1 playertouchsme for NPCs the player has walked onto
            if getattr(self.server, 'npc_manager', None):
                await self.server.npc_manager.check_touches(self)

        # Corrections go back to the sender only (SETPROP_SENDBACK /
        # SETPROP_RETURN_REVERT, PlayerProps.cpp:149-171).
        corrections = {}
        # GRALATS (3) and GRALATS2 (83) from the client (PlayerProps.cpp:247-258,
        # 1118-1129): an equal value is ignored; with the NPC server the change
        # is refused and the current count sent back (SETPROP_RETURN_REVERT);
        # without it the count is stored, clamped to 9,999,999 / 999,999,999.
        for prop, cap in ((PLPROP.RUPEESCOUNT, 9_999_999),
                          (PLPROP_GRALATS2, GRALATS_MAX)):
            if prop not in props or props[prop] == self.rupees:
                continue
            if getattr(self.server.config, 'serverside', True):
                corrections[prop] = self.rupees
            else:
                self.rupees = max(0, min(int(props[prop]), cap))
        if nickname_adjusted:
            corrections[PLPROP.NICKNAME] = self.nickname
        if carry_reverted:
            corrections[PLPROP.CARRYNPC] = self.npc_id
        if z_reverted:
            corrections[PLPROP.Z] = int(self.z)
            corrections[PLPROP.Z2] = self.z
        if corrections:
            await self.send_props(corrections)

    def _adjacent_level(self, level_name: str):
        """Levels PLI_ADJACENTLEVEL may name: a sublevel of the player's own
        gmap, else a level the server already holds in memory. Never one that
        merely exists on disk (PlayerClientPackets.cpp:994-1014)."""
        world = self.server.world
        if self.level is not None:
            gmap_info = world.get_gmap_for_level(self.level.name)
            if gmap_info and gmap_info[0].find_level(level_name) is not None:
                return world.get_level(level_name)
        for cached in world.get_all_levels():
            if cached.name == level_name:
                return cached
        return None

    @handles(PLI.ADJACENTLEVEL)
    async def _handle_adjacent_level(self, data: bytes):
        """PLI_ADJACENTLEVEL: the client asks for a neighbour's static data,
        its cached mod time first (PlayerClientPackets.cpp:1001-1030). The
        answer is the static block, then the level is recorded as seen for
        the static data (cacheStaticLevelAsSeen, :1017, :1027); the player
        stays put, no dynamic data and no PLO_SETACTIVELEVEL go out."""
        reader = PacketReader(data)
        cached_time = reader.read_gint5()
        level_name = reader.remaining().decode('latin-1', errors='replace')
        if not level_name:
            return
        level = self._adjacent_level(level_name)
        if not level:
            logger.debug(f"Adjacent level not served: {level_name}")
            return
        await self.send_static_level_data(level, cached_time)
        self.visited_levels.record_static(level.name)

    @handles(PLI.ENTERLEVEL)
    async def _handle_enter_level(self, data: bytes):
        """PLI_ENTERLEVEL `{46}{GCHAR 1}`: the client has entered its level or
        gmap segment; the payload is not read (PlayerClientPackets.cpp:1459)."""
        await self.enter_level_packet()
