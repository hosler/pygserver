"""Chat, private messages, player flags and triggeractions."""

import logging

from ..lookup import player_by_id
from ..protocol.constants import PLI, PLO, PLTYPE
from ..trigger_commands import dispatch_trigger_command
from ..protocol.packets import (
    PacketReader,
    build_chat,
    build_private_message,
    build_show_img_player,
    build_relay,
)
from .registry import handles

logger = logging.getLogger(__name__)


def _is_server_flag(name: str) -> bool:
    """PlayerClientPackets.cpp:663,705: a flag is a server flag when its name
    contains `server.` anywhere, not only as a prefix."""
    return 'server.' in name


class CommunicationHandlers:
    """Mixin: PLI_TOALL/PRIVATEMESSAGE/SHOWIMG, PLI_FLAG*, PLI_TRIGGERACTION."""

    @handles(PLI.TOALL)
    async def _handle_chat(self, data: bytes):
        """Handle PLI_TOALL chat packet."""
        reader = PacketReader(data)
        # PLI_TOALL is gchar-length-prefixed then the raw message (client's
        # build_chat matches GServer-v2 Player::msgPLI_TOALL readString(
        # readGUChar())). Reading remaining() instead kept the length byte as
        # the message's first char — every relayed line gained a leading
        # chr(len+32) garbage character. (The QA chat test used a substring
        # match, so it never caught this; a playtester saw it immediately.)
        message = reader.read_gstring().strip()

        if not message or self.is_muted:
            return

        self.chat = message
        logger.info(f"[Chat] {self.nickname}: {message}")

        # PLI_TOALL reaches every logged-in player.
        if self.level:
            packet = build_chat(self.id, message)
            await self.server.broadcast_to_all(packet)

            # Trigger NPC events
            await self.server.npc_manager.on_player_chats(self, message)

    @handles(PLI.PRIVATEMESSAGE)
    async def _handle_private_message(self, data: bytes):
        """Handle PLI_PRIVATEMESSAGE packet.

        Format: [gshort count][gshort player_id]*count[raw message].
        """
        if self.is_muted:
            return

        reader = PacketReader(data)
        # Player.cpp:1850-1852: a readGUShort count, then readGUShort ids.
        # The ids stop at the end of the data; the reference keeps reading
        # zero bytes (id 61408) up to the count.
        count = reader.read_unsigned_gshort()
        target_ids = []
        while len(target_ids) < count and reader.pos + 1 < len(reader.data):
            target_ids.append(reader.read_unsigned_gshort())
        message = reader.remaining().decode('latin-1', errors='replace')
        is_mass = len(target_ids) > 1

        for target_id in target_ids:
            # ids >= 16000 are external pseudo-players (channels / channel
            # users, see irc.py) - GServer-v2 branches the same way
            # (Player.cpp:1639-1651, cross-server pmExternalPlayer).
            if target_id >= 16000:
                irc = getattr(self.server, 'irc_manager', None)
                if irc is not None:
                    await irc.route_external_pm(self, target_id, message)
                continue
            target = player_by_id(self.server, target_id, PLTYPE.ANYPLAYER)  # Player.cpp:1892
            if target:
                packet = build_private_message(
                    self.id, self.nickname, message, is_mass=is_mass
                )
                await target.send_raw(packet)

    @handles(PLI.SHOWIMG)
    async def _handle_show_img(self, data: bytes):
        """Handle PLI_SHOWIMGPLAYER (24).

        The reference relays the client's bytes unchanged as
        PLO_SHOWIMGPLAYER with the sender's id to the players around the
        sender, the sender excluded: the 3x3 on a gmap, the level otherwise
        (msgPLI_SHOWIMGPLAYER, PlayerClientPackets.cpp:814-818). It does not
        look at the mute state.
        """
        if not self.level:
            return
        await self.server.broadcast_nearby(
            self.level.name, build_show_img_player(self.id, data),
            exclude={self.id})

    @handles(PLI.FLAGSET)
    async def _handle_flag_set(self, data: bytes):
        """Handle PLI_FLAGSET packet."""
        reader = PacketReader(data)
        flag_data = reader.remaining().decode('latin-1', errors='replace')
        serverside = getattr(getattr(self.server, 'config', None), 'serverside', False)
        # GServer-v2 PlayerClientPackets.cpp:651-674 (msgPLI_FLAGSET): with
        # an NPC server, protect clientr.*/serverr.* and keep server.* local.
        if (serverside and flag_data.partition('=')[0].strip().startswith(
                ('clientr.', 'serverr.'))):
            return
        # PlayerClientPackets.cpp:663-668: with `dontaddserverflags` a server
        # flag set is swallowed, never falling through to a client flag.
        dont_add = getattr(getattr(self.server, 'config', None),
                            'dontaddserverflags', False) is True
        if '=' not in flag_data:
            name = flag_data.strip()
            if _is_server_flag(name) and not serverside:
                if not dont_add:
                    await self.server.set_flag(name, "")
            else:
                self.flags[name] = True
            return
        name, value = flag_data.split('=', 1)
        name = name.strip()
        value = value.strip()
        if _is_server_flag(name) and not serverside:
            if dont_add:
                return
            if value:
                await self.server.set_flag(name, value)
            else:
                await self.server.del_flag(name)
            return
        if value:
            self.flags[name] = value
        else:
            self.flags.pop(name, None)

    @handles(PLI.FLAGDEL)
    async def _handle_flag_del(self, data: bytes):
        """Handle PLI_FLAGDEL packet."""
        flag_name = data.decode('latin-1', errors='replace').strip()
        serverside = getattr(getattr(self.server, 'config', None), 'serverside', False)
        # GServer-v2 PlayerClientPackets.cpp:699-717 (msgPLI_FLAGDEL):
        # protect read-only flags; only route server.* globally without an NPC server.
        if (flag_name.startswith('clientr.')
                or (serverside and flag_name.startswith('serverr.'))):
            return
        if _is_server_flag(flag_name) and not serverside:
            # PlayerClientPackets.cpp:707: `dontaddserverflags` blocks deletes too.
            if getattr(getattr(self.server, 'config', None),
                       'dontaddserverflags', False) is not True:
                await self.server.del_flag(flag_name)
        else:
            self.flags.pop(flag_name, None)

    @handles(PLI.TRIGGERACTION)
    async def _handle_trigger_action(self, data: bytes):
        """Handle PLI_TRIGGERACTION packet.

        Wire format (GServer-v2 msgPLI_TRIGGERACTION, PlayerClientPackets.cpp):
            {GUINT3 npc_id}{GCHAR x*2}{GCHAR y*2}{action CSV}
        npc_id is a 3-byte GInt (readGUInt() == readGInt(), 3 bytes on the
        wire, not 4) - it must be consumed before x/y or every triggeraction
        parses garbage.
        """
        reader = PacketReader(data)
        npc_id = reader.read_unsigned_gint3()
        x = reader.read_gchar() / 2.0
        y = reader.read_gchar() / 2.0
        action = reader.remaining().decode('latin-1', errors='replace')
        await self._dispatch_trigger_action(x, y, action, data)

    async def _dispatch_trigger_action(self, x: float, y: float, action: str,
                                       data: bytes = b'', relay: bool = True):
        """The body of PLI_TRIGGERACTION after the packet is read. The 3D text
        channel (world3d/textchannel.py) calls it with ``relay=False`` so a
        link's trigger takes the same checks and serverside dispatch as a TCP
        one but is not shown to the other players of the level."""
        logger.debug(f"Trigger action at ({x}, {y}): {action}")

        if await dispatch_trigger_command(self.server, self, action):
            return

        # Handle serverside triggers
        # PlayerClientPackets.cpp:1081-1082, 1312-1319: the trimmed,
        # lower-cased action name decides; with the NPC server every name
        # starting with `server` is consumed (handle_trigger_action).
        handled = False
        from ..gs2 import parse_csv_tolerant
        fields = parse_csv_tolerant(action)
        first = fields[0].strip().lower() if fields else ''
        if first.startswith('server'):
            handled = await self.server.handle_trigger_action(self, x, y, action)

        # Relay to other players on the level (GServer-v2 msgPLI_TRIGGERACTION:
        # sendPacketToOneLevelPart(..., { m_id }) when sendplayertriggers=true,
        # the default; excludes the sender).
        # PlayerClientPackets.cpp:1310: `sendplayertriggers = false` keeps the
        # relay off; NPC events below still run.
        config_relay = getattr(getattr(self.server, 'config', None),
                               'sendplayertriggers', True) is not False
        if relay and self.level and not handled and config_relay:
            # :1325: the client's bytes behind its id, unchanged.
            packet = build_relay(PLO.TRIGGERACTION, data, self.id)
            await self.server.broadcast_to_level(self.level.name, packet, exclude={self.id})

        # Notify NPC manager
        if not handled:
            await self.server.npc_manager.on_trigger_action(self, x, y, action)
