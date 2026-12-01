"""
pygserver.level_entry - entering, leaving and re-entering levels

The reference server's modern-generation level path (GServer-v2
server/src/player/PlayerClient.cpp), mixed into Player:

- `warp`: a server warp (login, scripts, RC, death). PLO_PLAYERWARP or
  PLO_PLAYERWARP2 goes out first, then the level (PlayerClient::warp,
  :1229-1275).
- `client_warp`: PLI_LEVELWARP / PLI_LEVELWARPMOD
  (PlayerClientPackets.cpp:52-102). A plain level is entered without any
  PLAYERWARP (Player::enterLevel, Player.cpp:1250-1285); a gmap segment gets
  its static data first, then the gmap warp (:73-82).
- `send_static_level_data` / `send_dynamic_level_data`: the two halves of an
  entry (PlayerClient.cpp:1481-1661). The board is skipped when the client
  names a cache time that is not older than the level's.
- `gmap_hop`: crossing gmap segments by the client's GMAPLEVELX/Y props
  (PlayerProps.cpp:906-934): the old segment is recorded as left and nothing
  is sent; the client's PLI_ENTERLEVEL then asks for the new segment's
  dynamic data (`enter_level_packet`, PlayerClientPackets.cpp:1459-1491).

pygserver keeps one Level per gmap segment where the reference has one gmap
Level with sub-levels, so "the same level" below means the same level or the
same gmap, and a gmap hop moves the player between segment Levels without
any leave or enter packets.

Original clients (type-0 logins at 1.411 or below, `is_original_client`) get
the reference's PlayerClientOriginal entry instead (PlayerClientOriginal.cpp):
PLAYERWARP only, a board with no layers or heights, the level name only for
the first level of the connection, links and signs always, no ghost icon, no
Z prop and no second dynamic pass.

On a gmap an original client is served as the reference does
(`_warp_original_gmap`). PlayerClient::warp(name) turns a segment name into a
position on the gmap level, and Original::warp then sends PLAYERWARP (never
PLAYERWARP2) with the GMAP's name and a position local to the player's STORED
map position, which it never updates, unlike PlayerClient::warp
(PlayerClientOriginal.cpp:39-53 against PlayerClient.cpp:1291-1296). An
original client never sends the map-position props, so that position stays
(0, 0): entering segment (1, 1) at (30, 30) is tile (94, 94) of the gmap.
enterLevel then serves the sub-level at the stored position (:63-86): its
board, name, links, signs and chests, with the player on that segment's Level
(its x and y are the gmap tile position). The NPCs are the 3x3 around the
GLOBAL position (Level::findNPCsInRangeForData, Level.cpp:3425-3477), the
active level naming the gmap (Level.cpp:1469-1472). A warp inside the gmap
only sets X2 and Y2 (:41-44).
"""

import logging
import math
from typing import TYPE_CHECKING, List, Optional

from . import level_cache
from .attachments import absolute_position, clear_attachment
from .handlers.versions import client_version, is_original_client
from .level import gmap_file_name
from .link_sign_touch import level_data_has_links, level_data_has_signs
from .protocol.constants import PLPROP
from .protocol.packets import (
    build_board_layer_raw,
    build_board_packet_raw,
    build_ghost_icon,
    build_is_leader,
    build_level_board,
    build_level_link,
    build_level_modtime,
    build_level_name,
    build_level_sign,
    build_npc_props,
    build_other_player_props,
    build_player_left,
    build_player_props,
    build_raw_data_announcement,
    build_set_active_level,
    build_warp,
    build_warp2,
    build_warp_failed,
)

if TYPE_CHECKING:
    from .level import Level

logger = logging.getLogger(__name__)


def raw_packet(packet: bytes) -> bytes:
    """`packet` behind the PLO_RAWDATA announcement of its size."""
    return build_raw_data_announcement(len(packet)) + packet


class LevelTransitions:
    """Mixin for Player: level membership and the level packets."""

    # -- lookups ------------------------------------------------------------

    def _gmap_of(self, level):
        """(gmap, cell x, cell y) of the level's segment, whoever the client."""
        if level is None:
            return None
        return self.server.world.get_gmap_for_level(level.name)

    def _gmap_info(self, level):
        if is_original_client(self):
            # No map position is kept for a 1.x client, so none of the modern
            # gmap handling applies to it (module docstring).
            return None
        return self._gmap_of(level)

    # PlayerClientOriginal::m_firstLevel (PlayerClientOriginal.h:45): the level
    # name goes out once per connection.
    _original_name_sent = False

    def wire_level_name(self, level=None) -> str:
        """PlayerClient::getLevelName: the gmap on a gmap, else the level."""
        level = self.level if level is None else level
        if level is None:
            return ""
        info = self._gmap_info(level)
        return gmap_file_name(info[0]) if info else level.name

    def _same_world(self, level) -> bool:
        """`account.level == level->levelName` (PlayerClient.cpp:1240): the
        same level, or a segment of the gmap the player is on."""
        if self.level is None:
            return False
        if self.level is level:
            return True
        here, there = self._gmap_info(self.level), self._gmap_info(level)
        return (here is not None and there is not None
                and here[0].name == there[0].name)

    async def _inform_if_level_leader(self) -> None:
        """checkAndInformIfLevelLeader (PlayerClient.cpp:1663-1674): the
        first player of the level the player is on; never on a gmap (pygserver
        has no single-player levels)."""
        level = self.level
        if level is None or self._gmap_info(level):
            return
        if level.is_player_leader(self):
            await self.send_raw(build_is_leader())

    # -- entry points -------------------------------------------------------

    async def warp(self, level_name: str, x: float, y: float):
        """Server-initiated warp (PlayerClient::warp, PlayerClient.cpp:1215).
        A position that is not a finite number is refused: it would reach the
        player's state and every packet builder (no reference equivalent)."""
        logger.info(f"Player {self.id} warping to {level_name} at ({x}, {y})")
        try:
            finite = math.isfinite(float(x)) and math.isfinite(float(y))
        except (TypeError, ValueError):
            finite = False
        if not finite:
            logger.warning(f"Player {self.id}: warp to {level_name} refused, "
                           f"position ({x}, {y}) is not finite")
            return
        level = self.server.world.get_level(level_name)
        if not level:
            await self._warp_not_found(level_name)
            return
        await self._warp_to(level, x, y, None)

    async def client_warp(self, level_name: str, x: float, y: float,
                          cached_time: Optional[int]):
        """msgPLI_LEVELWARP / PLI_LEVELWARPMOD (PlayerClientPackets.cpp:52-114).
        `cached_time` is the client's mod time from PLI_LEVELWARPMOD, None for
        PLI_LEVELWARP (:54-56).

        With the NPC server present and `clientsidelinks` off the client may
        not change its own level: PLO_WARPFAILED names the level (:63-67).
        A warp that did not happen falls back to the player's own level at
        its own position, which changes nothing, and with no level to the
        `unstickmelevel` place (:97-111)."""
        logger.info(f"Player {self.id} client warp to {level_name} at ({x}, {y})")
        config = getattr(self.server, 'config', None)
        success = False
        if (getattr(config, 'serverside', True)
                and not getattr(config, 'clientsidelinks', False)):
            await self.send_raw(build_warp_failed(level_name))
        elif level_name.endswith('.gmap'):
            # :70-73: a warp naming the gmap itself is a gmap warp to the
            # map position the coordinates fall in.
            gmap = self.server.world.get_gmap(level_name[:-len('.gmap')])
            segment = None
            gx = gy = 0
            if gmap is not None:
                if is_original_client(self):
                    # PlayerClientPackets.cpp:70-73 into
                    # PlayerClientOriginal.cpp:39-86: no lookup; the position
                    # is kept as given and the sub-level at map position
                    # (0,0) is served.
                    name = gmap.get_level_at(0, 0)
                else:
                    gx, gy = int(x // 64), int(y // 64)
                    name = gmap.get_level_at(gx, gy)
                segment = self.server.world.get_level(name) if name else None
            if segment is None:
                # PlayerClient::warp(name) on a level that will not load.
                await self.send_raw(build_warp_failed(level_name))
            else:
                await self._warp_to(segment, x - gx * 64, y - gy * 64, cached_time)
                success = True
        else:
            level = self.server.world.get_level(level_name)
            if level is not None and self._gmap_of(level):
                # :79-87: a gmap segment's static data goes out first, then
                # the gmap warp, whose entry sends it a second time.
                await self.send_static_level_data(level, cached_time)
                await self._warp_to(level, x, y, cached_time)
                success = True
            elif level is not None:
                await self._enter_level(level, x, y, cached_time)
                success = True
        if success:
            return
        if self.level is not None:
            # warp(level->levelName, getGlobalPosition()): the same level, so
            # only setPosition with the position the player already has.
            return
        config_level = getattr(config, 'unstickmelevel', 'onlinestartlocal.nw')
        await self.warp(config_level, getattr(config, 'unstickmex', 30.0),
                        getattr(config, 'unstickmey', 30.5))

    async def _warp_not_found(self, level_name: str):
        """A destination that cannot be loaded leaves the player where it is.
        pygserver re-anchors the client with a warp and a re-send of the
        current level (the player is never detached first)."""
        logger.warning(f"Level not found: {level_name}")
        if self.level:
            await self.send_raw(build_warp(*absolute_position(self), self.level.name))
            await self._send_level(self.level)

    async def _warp_to(self, level, x: float, y: float,
                       cached_time: Optional[int]):
        """PlayerClient::warp(level, ...) (PlayerClient.cpp:1229-1275)."""
        if is_original_client(self) and self._gmap_of(level):
            await self._warp_original_gmap(level, x, y, cached_time)
            return
        if self._same_world(level):
            await self._set_position(level, x, y)
            return
        info = self._gmap_info(level)
        if info:
            _, gx, gy = info
            warp_packet = build_warp2(x, y, gmap_file_name(info[0]), gx, gy,
                                     getattr(self, 'z', None))
        else:
            warp_packet = build_warp(x, y, level.name)
        await self._change_level(level, x, y, cached_time, warp_packet)

    async def _warp_original_gmap(self, level, x: float, y: float,
                                  cached_time: Optional[int]):
        """PlayerClientOriginal::warp and enterLevel for a gmap segment
        (PlayerClientOriginal.cpp:31-86; module docstring). (x, y) is local to
        `level`; the stored map position is (0, 0)."""
        gmap, cx, cy = self._gmap_of(level)
        x, y = x + cx * 64, y + cy * 64
        here = self._gmap_of(self.level)
        if here is not None and here[0] is gmap:
            # :39-44: `account.level == level->levelName`.
            await self._set_position(self.level, x, y)
            return
        name = gmap.get_level_at(0, 0)
        target = self.server.world.get_level(name) if name else None
        warp_packet = build_warp(x, y, gmap_file_name(gmap))
        if target is None:
            # :64-70: no sub-level at the map position; the client is told
            # the warp happened and then that it failed.
            await self._release_carried_state()
            old = self._detach()
            await self.send_raw(warp_packet)
            if old is not None:
                await self._announce_leave(old)
            await self.send_raw(build_warp_failed(gmap_file_name(gmap)))
            return
        await self._change_level(target, x, y, cached_time, warp_packet)

    async def _enter_level(self, level, x: float, y: float,
                           cached_time: Optional[int]):
        """Player::enterLevel (Player.cpp:1250-1285): no PLAYERWARP; the same
        level only moves the player."""
        if self.level is level:
            await self._set_position(level, x, y)
            return
        await self._change_level(level, x, y, cached_time, b"")

    # -- level change -------------------------------------------------------

    async def _release_carried_state(self):
        """A level change breaks NPC carry and attachment links and drops a
        held bomb (TServerPlayer.cpp:140-160)."""
        # The reference moves the carried NPC with the player
        # (PlayerClient.cpp:1556-1583); pygserver releases the carry and leaves
        # the NPC where it is until pickup, throw and disconnect are modelled
        # together.
        if (getattr(self, 'npc_id', 0) or getattr(self, 'attach_npc', (0, 0))[1]
                or getattr(self, '_attachment_position_unknown', False)):
            await self.send_props({PLPROP.CARRYNPC: 0, PLPROP.ATTACHNPC: (0, 0)})
        self.npc_id = 0
        clear_attachment(self)
        manager = getattr(self.server, 'combat_manager', None)
        if manager is not None and manager.discard_held_bomb(self.id) is not None:
            self.carrysprite = -1
            await self.send_props({PLPROP.CARRYSPRITE: -1})

    def _record_leave(self, level) -> None:
        """leaveSubLevel (PlayerClient.cpp:1406-1444): the record takes the
        leave time. NPC props changed before now are stamped first, so only
        later changes count as news on the way back."""
        now = level_cache.clock()
        observe = getattr(getattr(self.server, 'npc_manager', None),
                          'observe_level', None)
        if observe is not None:
            observe(level, now)
        self.visited_levels.record_leave(level.name, now)

    def _detach(self):
        """The synchronous half of leaveLevel: record, then leave the
        level's player list (PlayerClient.cpp:1362-1365).

        The record goes on the cell actually being left. The reference reads
        the cell from the position warp() has already overwritten with the
        destination (:1357), so a warp marks the destination's cell (0,0 off a gmap)
        as visited on the old gmap, a cell never entered; not reproduced."""
        old = self.level
        if old is not None:
            self._record_leave(old)
            old.remove_player(self)
            self.level = None
        return old

    async def _announce_leave(self, old, destination=None):
        """The packet half of leaveLevel (PlayerClient.cpp:1367-1396): the new
        leader of a plain level is told, the players around the leaver get
        JOINLEAVELVL=0 for it (sendPacketToNearby, the 3x3 on a gmap, :1390)
        and the leaver gets it for each player in its sync range (:1392-1396).

        `destination` is ((cell x, cell y), x, y): the position warp() has
        already stored when it calls leaveLevel (:1246-1272), the (0, 0) cell
        for a destination off every gmap. Both ranges are taken around it on
        the old gmap, as the reference does, so a player that leaves the gmap
        from a far cell announces itself around the cell it arrives in; the
        packet that re-levels it for everybody is the location update sent
        at the end of the level change (:1327-1339). Without a destination
        (a reload) the leaver's own cell and position are used."""
        if (not self._gmap_info(old)
                and old.get_leader_id() is not None):
            new_leader = self.server.get_player(old.get_leader_id())
            if new_leader:
                await new_leader.send_raw(build_is_leader())
        npc_manager = getattr(self.server, 'npc_manager', None)
        if npc_manager is not None:
            await npc_manager.on_player_leaves(self, old)
        audience = getattr(self.server, 'audience', None)
        if audience is None:
            return
        if destination is not None:
            cell, x, y = destination
        else:
            cell, (x, y) = None, absolute_position(self)
        for other in audience.players_in_range_for_data(
                old.name, exclude={self.id}, cell=cell):
            await other.send_raw(build_player_left(self.id))
        for other in audience.players_in_range_for_sync(
                old.name, x, y, exclude={self.id}, cell=cell):
            await self.send_raw(build_player_left(other.id))

    async def leave_level(self):
        """PlayerClient::leaveLevel on its own (a level reload)."""
        old = self._detach()
        if old is not None:
            await self._announce_leave(old)

    async def _change_level(self, level, x: float, y: float,
                            cached_time: Optional[int], warp_packet: bytes):
        """PlayerClient::enterLevel on a level change
        (PlayerClient.cpp:1277-1350), preceded by the warp packet when there
        is one."""
        await self._release_carried_state()
        # Membership flips synchronously, with no await between leaving the
        # old level and joining the new one: level broadcasts read
        # player.level live, so a gap would let a concurrent NPC or chest
        # update for the old level reach a client that has already switched.
        old = self._detach()
        self.x = x
        self.y = y
        self._last_absolute_position = (x, y)
        self.level = level
        level.add_player(self)
        self._level_changed_3d()

        if warp_packet:
            await self.send_raw(warp_packet)
        if old is not None:
            target = self._gmap_info(level)
            await self._announce_leave(
                old, ((target[1], target[2]) if target else (0, 0), x, y))
        horse_manager = getattr(self.server, 'horse_manager', None)
        if horse_manager is not None:
            await horse_manager.handle_player_warp(self, old, level)

        # PlayerClient::enterLevel (PlayerClient.cpp:1340-1366): the static
        # and dynamic data, Z on the first level, then enterSubLevel, which
        # sends the dynamic data a second time.
        await self.send_static_level_data(level, cached_time)
        await self.send_dynamic_level_data(level)

        if is_original_client(self):
            # PlayerClientOriginal::enterLevel (PlayerClientOriginal.cpp:
            # 83-125): one dynamic pass, no Z prop, the sparring rule and the
            # location updates inline after it.
            await self._announce_entry(level)
        else:
            # :1352-1357: the client ignores Z until its first level is in.
            if not getattr(self, 'level_loaded', True):
                await self.send_props({PLPROP.Z: int(self.z)})

            await self.enter_sub_level(level)

        npc_manager = getattr(self.server, 'npc_manager', None)
        if npc_manager is not None:
            await npc_manager.on_player_enters(self, level)

    def _level_changed_3d(self) -> None:
        """Cross-play (world3d/bridge.py): a 3D presence that lands off the
        3D window stops being one here, before any enter event or hit; one
        attribute read with the option off."""
        bridge = getattr(self.server, 'bridge3d', None)
        if bridge is not None:
            bridge.level_changed(self)

    # -- same level ---------------------------------------------------------

    async def _set_position(self, level, x: float, y: float):
        """PlayerClient::setPosition (PlayerClient.cpp:1182-1201): the
        position props are set as the server, which runs the gmap hop for a
        new map position and sends what changed back to the source; the
        shared ones go to the other players too (PlayerProps.cpp:1225-1248)."""
        changed = {}
        if x != self.x:
            changed[PLPROP.X2] = x
        if y != self.y:
            changed[PLPROP.Y2] = y
        self.x, self.y = x, y
        self._last_absolute_position = (x, y)
        info = self._gmap_info(level)
        here = self._gmap_info(self.level)
        if info and here and level is not self.level:
            gmap, gx, gy = info
            _, cx, cy = here
            axes = []
            if gx != cx:
                axes.append((PLPROP.GMAPLEVELX, gx))
            if gy != cy:
                axes.append((PLPROP.GMAPLEVELY, gy))
            changed.update(axes)
            await self.gmap_hop(gmap, axes)
        if changed:
            await self.send_props(changed)
            await self.server.broadcast_nearby(
                self.level.name, build_other_player_props(self.id, changed),
                exclude={self.id})

    # -- gmap hops ----------------------------------------------------------

    async def gmap_hop(self, gmap, axes) -> None:
        """Run the GMAPLEVELX / GMAPLEVELY setters (PlayerProps.cpp:906-934)
        for `axes`, (prop, new value) pairs in the order they are set. Each
        records the cell being left, so a diagonal hop passes through the
        cell at the new value of the first axis and the old value of the
        second, which is recorded too. Nothing goes to the client."""
        here = self._gmap_info(self.level)
        if here is None:
            return
        _, cx, cy = here
        for prop, value in axes:
            if prop == PLPROP.GMAPLEVELX:
                cx = value
            else:
                cy = value
            name = gmap.get_level_at(cx, cy)
            target = self.server.world.get_level(name) if name else None
            if target is None:
                # A cell with no level: the reference sends nothing for it
                # and records nothing when leaving it (leaveSubLevel(nullptr)).
                continue
            await self._hop_to(target)

    async def apply_client_map_position(self, axes) -> None:
        """GMAPLEVELX / GMAPLEVELY from PLI_PLAYERPROPS, in wire order
        (PlayerProps.cpp:906-934). An unchanged value is ignored; off a gmap
        the prop is sent back with the current value (SETPROP_RETURN_REVERT);
        a value outside the map is clamped into it (clampMapPositionToLevel).
        pygserver also reverts a hop whose final cell has no level, since it
        cannot keep a player on a cell without one."""
        info = self._gmap_info(self.level)
        cx, cy = (info[1], info[2]) if info else (0, 0)
        current = {PLPROP.GMAPLEVELX: cx, PLPROP.GMAPLEVELY: cy}
        reverts = {}
        moves = []
        for prop, value in axes:
            if value == current[prop]:
                continue
            if info is None:
                reverts[prop] = current[prop]
                continue
            limit = info[0].width if prop == PLPROP.GMAPLEVELX else info[0].height
            value = max(0, min(int(value), limit - 1))
            if value == current[prop]:
                continue
            moves.append((prop, value))
        if moves:
            fx, fy = cx, cy
            for prop, value in moves:
                if prop == PLPROP.GMAPLEVELX:
                    fx = value
                else:
                    fy = value
            name = info[0].get_level_at(fx, fy)
            if name and self.server.world.get_level(name) is not None:
                await self.gmap_hop(info[0], moves)
            else:
                reverts.update((prop, current[prop]) for prop, _ in moves)
        if reverts:
            await self.send_props(reverts)

    async def _hop_to(self, target) -> None:
        """The GMAPLEVELX / GMAPLEVELY setter (PlayerProps.cpp:906-934):
        leaveSubLevel on the cell left, then the map position is stored.
        Nothing is sent: the new cell's dynamic data waits for the client's
        PLI_ENTERLEVEL (enter_level_packet)."""
        old = self.level
        if old is target:
            return
        self._record_leave(old)
        old.remove_player(self)
        self.level = target
        target.add_player(self)
        self._level_changed_3d()
        npc_manager = getattr(self.server, 'npc_manager', None)
        if npc_manager is not None:
            await npc_manager.on_player_leaves(self, old)
        horse_manager = getattr(self.server, 'horse_manager', None)
        if horse_manager is not None:
            await horse_manager.handle_player_warp(self, old, target)
        if npc_manager is not None:
            await npc_manager.on_player_enters(self, target)

    async def enter_level_packet(self) -> None:
        """msgPLI_ENTERLEVEL (PlayerClientPackets.cpp:1459-1491): enterSubLevel
        on the player's cell, then the cell and, on a gmap, its eight
        neighbours are recorded as seen for the dynamic data."""
        level = self.level
        if level is None:
            return
        await self.enter_sub_level(level)
        record = self.visited_levels
        record.record_dynamic(level.name)
        info = self._gmap_info(level)
        if info is None:
            return
        gmap, cx, cy = info
        for j in (-1, 0, 1):
            for k in (-1, 0, 1):
                if j == 0 and k == 0:
                    continue
                name = gmap.get_level_at(cx + j, cy + k)
                if name and self.server.world.get_level(name) is not None:
                    record.record_dynamic(name)

    async def enter_sub_level(self, level) -> None:
        """PlayerClient::enterSubLevel (PlayerClient.cpp:1370-1410): the
        dynamic data, the sparring-zone AP rule, then the location for every
        client (the minimap) and the roster entry for the control clients."""
        await self.send_dynamic_level_data(level)
        await self._announce_entry(level)

    async def _announce_entry(self, level) -> None:
        """The tail of enterSubLevel (PlayerClient.cpp:1379-1408), which
        PlayerClientOriginal::enterLevel repeats inline
        (PlayerClientOriginal.cpp:99-125)."""
        # :1379-1385: 100 AP drops to 99 with the counter at 1 on entering a
        # sparring segment.
        if getattr(level, 'is_sparring_zone', False) and getattr(self, 'ap', 0) == 100:
            self.ap_counter = 1
            self.ap = 99
            await self.send_props({PLPROP.ALIGNMENT: 99})
        minimap = build_other_player_props(self.id, {
            PLPROP.CURLEVEL: self.wire_level_name(level),
            PLPROP.X: self.x,
            PLPROP.Y: self.y,
        })
        broadcast_to_all = getattr(self.server, 'broadcast_to_all', None)
        if broadcast_to_all is not None:
            await broadcast_to_all(minimap, exclude={self.id})
        rc_manager = getattr(self.server, 'rc_manager', None)
        if rc_manager is not None:
            await rc_manager.notify_level_entry(self)

    # -- level data ---------------------------------------------------------

    @staticmethod
    def board_bytes(level) -> bytes:
        """BOARDPACKET then each extra layer, raw (PlayerClient.cpp:1474-1485)."""
        out = bytearray(raw_packet(build_board_packet_raw(level.get_base_board_packet())))
        for layer, tiles in sorted(level.board_layers.items()):
            out += raw_packet(build_board_layer_raw(layer, bytes(tiles)))
        return bytes(out)

    async def send_static_level_data(self, level, cached_time: Optional[int]):
        """sendStaticLevelData (PlayerClient.cpp:1481-1578).

        Before the first level of the session the client's cache time does
        not count (:1488); on a newmain server neither does it for a level
        the player has no record of (animated tiles, :1493-1497). A cache time
        equal to the level's sends nothing at all (:1500). Otherwise: the
        level name, a blank board before the first one, the board unless the
        cache time is set and not older (:1518), else an empty board; links
        and signs with the board; chests always; the mod time; on a gmap the
        gmap's name and an empty board point the client back at the map
        (:1568-1572)."""
        if is_original_client(self):
            await self._send_static_original(level, cached_time)
            return
        level_mod_time = level.mod_time
        loaded = getattr(self, 'level_loaded', True)
        if not loaded:
            cached_time = None
        config = getattr(self.server, 'config', None)
        if (str(getattr(config, 'generation', '') or '').lower() == 'newmain'
                and not self.visited_levels.visited(level.name)):
            cached_time = None
        if loaded and cached_time is not None and cached_time == level_mod_time:
            return

        out = bytearray(build_level_name(level.name))
        if not loaded:
            # :1512-1513: a blank board before the first one of the session.
            out += build_level_board(b"")
        sent_board = cached_time is None or cached_time < level_mod_time
        if sent_board:
            out += self.board_bytes(level)
        else:
            out += build_level_board(b"")
        if sent_board:
            # Withheld only with the NPC server present and the matching
            # clientside option off (:1551-1556; link_sign_touch).
            if level_data_has_links(config):
                for link in level.get_links():
                    out += build_level_link(
                        link['dest_level'], link['x'], link['y'],
                        link['width'], link['height'],
                        link['dest_x'], link['dest_y'])
            if level_data_has_signs(config):
                for (sx, sy), text in level.get_signs().items():
                    out += build_level_sign(sx, sy, text)
        item_manager = getattr(self.server, 'item_manager', None)
        if item_manager is not None:
            out += item_manager.chest_packets(self, level)
        out += build_level_modtime(level_mod_time)
        if self._gmap_info(level):
            out += build_level_name(self.wire_level_name() or level.name)
            out += build_level_board(b"")
        await self.send_raw(bytes(out))
        await self._inform_if_level_leader()

    async def send_dynamic_level_data(self, level):
        """sendDynamicLevelData (PlayerClient.cpp:1580-1661): board changes,
        then horses and baddies (not on a gmap), the ghost icon, the leader
        flag, the NPCs and the props exchange.

        On a gmap the NPCs are those of the 3x3 around the player's cell
        (Level::sendNPCsToPlayer, Level.cpp:1446-1481). The cutoff is the
        dynamic record of the cell entered, raised for each NPC to the record
        of the NPC's own cell when that is later (:1459-1465), so an NPC
        unchanged since its cell was last seen is not sent again. A
        sparring-zone NPC goes only to a player on its own cell (:1476-1477).
        PLO_SETACTIVELEVEL names an NPC's level when it changes from the last
        NPC's; with no carried NPC nothing names the player's level after
        (:1610-1613)."""
        if is_original_client(self):
            await self._send_dynamic_original(level)
            return
        since = self.visited_levels.dynamic_at(level.name)
        board_changes = getattr(self.server, 'board_changes', None)
        if board_changes is not None:
            # Every change on every entry for v6 (Level.cpp:483-530).
            packets = board_changes.join_packets(level, client_version(self))
            if packets:
                await self.send_raw(b"".join(packets))
        if not self._gmap_info(level):
            horse_manager = getattr(self.server, 'horse_manager', None)
            if horse_manager is not None:
                await horse_manager.send_level_horses(self, level)
            baddy_manager = getattr(self.server, 'baddy_manager', None)
            if baddy_manager is not None:
                await baddy_manager.send_level_baddies(self, level)
        await self.send_raw(build_ghost_icon(False))
        await self._inform_if_level_leader()
        await self._send_level_npcs(level, since)
        await self._exchange_level_props(level)

    async def _send_level_npcs(self, level, since: Optional[float],
                               cell=None) -> None:
        """Level::sendNPCsToPlayer, shared by both entry flavours. `cell` is
        the map position the 3x3 is taken around when that is not the
        level's own (an original client's global position)."""
        active = None
        for npc in self.server.audience.npcs_in_range_for_data(level.name, cell):
            owner = npc.wire_level_name()
            if owner != active:
                await self.send_raw(build_set_active_level(owner))
                active = owner
            elif (getattr(npc, 'is_sparring_zone', False)
                  and npc.level is not level):
                continue
            # Divergence: the reference raises one shared cutoff, so a later
            # NPC keeps an earlier NPC's raise, and it throws on a first
            # visit (`time.value()` of an empty optional, Level.cpp:1463);
            # here each NPC gets its own cutoff and no record means no cutoff.
            cutoff = since
            seen = self.visited_levels.dynamic_at(getattr(npc.level, 'name', ''))
            if seen is not None and (cutoff is None or seen > cutoff):
                cutoff = seen
            await self._send_npc(npc, cutoff)

    async def _exchange_level_props(self, level) -> None:
        # Exchange props with the players in sync range (:1642-1658): on a
        # gmap the syncdistancex/y box around the player, else the level.
        x, y = absolute_position(self)
        for other in self.server.audience.players_in_range_for_sync(
                level.name, x, y, exclude={self.id}):
            await self.send_raw(other.build_props_packet())
            await other.send_raw(self.build_props_packet())

    async def _send_static_original(self, level, cached_time: Optional[int]):
        """PlayerClientOriginal::sendStaticLevelData
        (PlayerClientOriginal.cpp:128-181). A level left earlier in the
        session gets only an empty board packet, the client "must" be sent
        one (:139-145), and no chests or mod time. Otherwise: with no client
        cache time, or one that differs from the level's (not "older" as on
        the modern path), the board alone with no layers or heights, the
        level name only the first time this connection gets a board, the
        links and signs always, and the mod time; a matching cache time
        sends an empty board. Chests follow either way (:178-179)."""
        level_mod_time = level.mod_time
        out = bytearray()
        if self.visited_levels.visited(level.name):
            out += build_level_board(b"")
        else:
            if cached_time is None or cached_time != level_mod_time:
                out += raw_packet(
                    build_board_packet_raw(level.get_base_board_packet()))
                if not self._original_name_sent:
                    out += build_level_name(level.name)
                self._original_name_sent = True
                for link in level.get_links():
                    out += build_level_link(
                        link['dest_level'], link['x'], link['y'],
                        link['width'], link['height'],
                        link['dest_x'], link['dest_y'])
                for (sx, sy), text in level.get_signs().items():
                    out += build_level_sign(sx, sy, text)
                out += build_level_modtime(level_mod_time)
            else:
                out += build_level_board(b"")
            item_manager = getattr(self.server, 'item_manager', None)
            if item_manager is not None:
                out += item_manager.chest_packets(self, level)
        await self.send_raw(bytes(out))

    async def _send_dynamic_original(self, level):
        """PlayerClientOriginal::sendDynamicLevelData
        (PlayerClientOriginal.cpp:184-249): board changes, horses and
        baddies (gmap or not), ISLEADER for the level's leader (no gmap
        test, no ghost icon), the NPCs from the static record of the level,
        then the props exchange. The carried NPC is released on a level
        change here as on the modern path."""
        board_changes = getattr(self.server, 'board_changes', None)
        if board_changes is not None:
            packets = board_changes.join_packets(level, client_version(self))
            if packets:
                await self.send_raw(b"".join(packets))
        horse_manager = getattr(self.server, 'horse_manager', None)
        if horse_manager is not None:
            await horse_manager.send_level_horses(self, level)
        baddy_manager = getattr(self.server, 'baddy_manager', None)
        if baddy_manager is not None:
            await baddy_manager.send_level_baddies(self, level)
        if level.is_player_leader(self):
            await self.send_raw(build_is_leader())
        cell = None
        if self._gmap_of(level) is not None:
            # findNPCsInRangeForData(getGlobalPosition()): the position is
            # local to the stored map position (0, 0), so the cell is its own.
            cell = (math.floor(self.x / 64), math.floor(self.y / 64))
        await self._send_level_npcs(
            level, self.visited_levels.static_at(level.name), cell)
        await self._exchange_level_props(level)

    async def _send_npc(self, npc, since: Optional[float]):
        """Level::sendNPCToPlayer (Level.cpp:1466-1488): the props stamped at
        or after `since` (all of them on a first visit), the bytecode only
        when props went, then the show-images and the move queue since."""
        props = npc.props_since(since)
        if props:
            await self.send_raw(build_npc_props(npc.id, props))
            bytecode = npc.build_bytecode_packet()
            if bytecode:
                await self.send_raw(bytecode)
        showimgs = npc.showimgs_since(since)
        if showimgs is not None:
            await self.send_raw(showimgs)
        if npc.move_queue:
            from .npc_motion import send_queue_to_player
            await send_queue_to_player(npc, self.server, self, since=since)

    async def _send_level(self, level: 'Level'):
        """The whole level as a fresh entry, with no warp packet: static
        data with no cached time, then the dynamic data."""
        await self.send_static_level_data(level, None)
        await self.send_dynamic_level_data(level)
