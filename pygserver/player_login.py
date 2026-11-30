"""
pygserver.player_login - login handshake and login completion.

Two entry points reach the same finish line, which is why completion lives in
one idempotent place:

1. local verification - Player._handle_login decodes the login packet, checks
   the password itself (or skips the check) and completes inline;
2. list-server verification - _handle_login returns as soon as the SVO_VERIACC2
   request is away, and ServerListClient calls Player.send_login() later, from
   its own task, when SVI_VERIACC2 comes back.

Both used to duplicate the logged-in flag, the list-server player registration
and the starting warp, so a fix landed in only one path. `complete_login` now
owns all three and is a no-op on a second call, which also covers the
ServerListClient.verify_account fallback that calls send_login() directly when
the list server is unreachable.
"""

import asyncio
import logging
import struct
import time
from typing import TYPE_CHECKING

from reborn_protocol.constants import PLTYPE

from .world3d import active_world3d
from .protocol.constants import PLPROP
from .allowed_versions import allowed_versions_for
from .handlers.versions import (
    CLVER_4_0211,
    CLVER_5_12,
    UNKNOWN_CLIENT_VERSION,
    client_version,
    version_for_token,
    version_id,
)
from .server_message import rpg_window_text, server_message_for
from .spar_rating import decay_deviation
from .protocol.builders.world import map_option_text
from .protocol.packets import (
    build_bigmap,
    build_minimap,
    build_clear_weapons,
    build_empty_server_text,
    build_flag_set,
    build_has_npc_server,
    build_player_props,
    build_serverlist_connected,
    build_signature,
    build_rc_chat,
    build_rc_max_upload_filesize,
    build_rpg_window,
    build_start_message,
    build_server_mode,
    build_staff_guilds,
    build_status_list,
    parse_login_packet,
)

if TYPE_CHECKING:
    from .player import Player

logger = logging.getLogger(__name__)

# Seconds a new connection has to deliver its whole login frame.
LOGIN_READ_TIMEOUT = 30.0

# Login type byte -> connection type (PlayerLogin.cpp:79-102, gs2lib
# IEnums.h:345-355), for the types this server serves. Not served: 2 (NPC
# server), 8 (WEB, a GEN_1 session) and every other byte.
ACCEPTED_LOGIN_TYPES = {
    0: PLTYPE.CLIENT,
    4: PLTYPE.CLIENT2,
    5: PLTYPE.CLIENT3,
    1: PLTYPE.RC,
    3: PLTYPE.NC,
    6: PLTYPE.RC2,
}


class LoginService:
    """Drives one player's login from the raw packet to the starting warp."""

    def __init__(self, player: 'Player'):
        self.player = player

    async def _read_login_frame(self):
        """The first frame's payload, [u16 BE len][payload], however the
        bytes arrive (IPacketHandler.h:225-231 waits for the whole bundle).
        Whatever follows it in the same reads goes to the packet buffer, as
        PlayerLogin hands its leftover buffer to the new player
        (PlayerLogin.cpp:108). Bounded by the 16-bit length and one overall
        LOGIN_READ_TIMEOUT; None when the peer closes first. Raises
        asyncio.TimeoutError when the frame is not complete in time."""
        player = self.player
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LOGIN_READ_TIMEOUT
        data = b''
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            chunk = await player.session.read(timeout=remaining)
            if not chunk:
                return None
            data += chunk
            if len(data) >= 2:
                length = struct.unpack('>H', data[:2])[0]
                if len(data) >= 2 + length:
                    rest = data[2 + length:]
                    if rest:
                        player._buffer.add_data(rest)
                    return data[2:2 + length]

    async def handle_login(self) -> bool:
        """Read and process the initial login packet. Returns False to drop."""
        player = self.player
        server = player.server
        try:
            packet_data = await self._read_login_frame()
            if not packet_data:
                return False

            # The login frame is plain zlib for every login type: PlayerLogin
            # keeps its default codec while it reads it (IPacketHandler.h:
            # 225-252, parseLoginPacket :380-385).
            codec = player.session.start_codec(0)
            # zuncompress2I retries as raw DEFLATE on a bad Adler-32 at login
            # (IPacketHandler.h:248, gs2lib CString.cpp:946-956), 64 KiB cap.
            decrypted = player.session.decode_login_frame(packet_data)
            if not decrypted:
                logger.warning(f"Failed to decode login from {player.id}")
                return False
            # parseLoginPacket reads one line (IPacketHandler.h:385).
            decrypted = decrypted.split(b'\n', 1)[0]

            # Parse login
            login = parse_login_packet(decrypted)
            logger.info(f"Login from {login.get('username', '?')}, protocol={login.get('protocol', '?')}")

            protocol = login.get('protocol', '')

            # PlayerLogin.cpp:79-102 maps `1 << byte` onto the client, RC, NC
            # and NPC-server classes and drops anything else without a reply.
            # pygserver has no NPC-server or WEB login. Checked before the
            # codec is chosen and before the account name is taken, so a
            # dropped connection carries no identity at all.
            raw_client_type = login.get('client_type', -1)
            if raw_client_type not in ACCEPTED_LOGIN_TYPES:
                logger.warning(
                    f"Rejected login from {player.id}: unsupported type byte "
                    f"{raw_client_type!r}")
                return False
            player.connection_type = ACCEPTED_LOGIN_TYPES[raw_client_type]
            game_client = bool(player.connection_type & PLTYPE.ANYCLIENT)

            # Select both directions for the lifetime of this connection
            # (PlayerClient.cpp:300-339). The server picks the generation
            # from the type byte, and for CLIENT from whether the token after
            # it is one it knows (parse_login_packet); the client never names
            # it directly.
            generation = login.get('encryption_generation', 5)
            key = login.get('encryption_key', 0)
            if generation == 5:
                codec.set_key(key)
            else:
                codec = player.session.start_codec(
                    key, generation=generation, game_client=game_client)

            if game_client:
                # getVersionID (gs2lib IUtil.cpp:290) for the token. An
                # unknown one stays CLVER_UNKNOWN (0), below every version
                # gate, as on the reference.
                player.client_version_id = version_id(protocol)
                known = version_for_token(protocol)
                player.client_version = (
                    known if known is not None else UNKNOWN_CLIENT_VERSION)
                if known is None:
                    logger.warning(f"Unknown client version token {protocol!r}")
                # PlayerClient.cpp:348-350: GEN_5 clients 4.0211 through
                # 5.12 leave the 1-3 byte tail of a compressed body
                # unciphered, so the receive cipher must leave it too.
                # Receive only: the send cipher keeps the default.
                if (generation == 5
                        and CLVER_4_0211 <= player.client_version_id <= CLVER_5_12):
                    codec.in_codec.allow_partial_iteration = False

                # PlayerClient.cpp:389-422: the allowedversions list is
                # checked before the player limit, the list server and any
                # account work, so a refused build leaves no account trace.
                allowed = allowed_versions_for(server)
                if not allowed.allows(player.client_version_id):
                    logger.info(
                        f"Refused login for {login.get('username', '')!r}: "
                        f"client version {protocol!r} not allowed")
                    await player.disconnect(allowed.disconnect_message())
                    return False

            # Store account info
            player.account_name = login.get('username', f'player_{player.id}')
            player.nickname = player.account_name

            # `onlystaff` needs only the account name, so a refused login must
            # not load or create an account file first (a flood of random names
            # would otherwise fill the accounts directory). RC and NC keep the
            # reference's own refusal text (Player.cpp:685-694 precedes :701).
            if (getattr(server.config, 'onlystaff', False) is True
                    and not server.is_staff(player.account_name)):
                logger.info(f"Refused non-staff login for {player.account_name!r}: staff only")
                await player.disconnect(
                    "You do not have RC rights."
                    if player.connection_type & (PLTYPE.ANYRC | PLTYPE.NC)
                    else "This server is currently restricted to staff only.")
                return False

            account_manager = getattr(server, 'account_manager', None)
            if account_manager:
                # QA fixtures restock ammo/reset position on disk between logins.
                # Refresh idle accounts like GServer-v2/server/src/player/Player.cpp:663-666
                # and server/src/loader/flatfile/FlatFileAccountLoader.cpp:100-116.
                # Only the cache is refreshed here; the account is created and
                # copied onto the player in complete_login, once every refusal
                # has passed (Player.cpp:663 loads inside sendLogin).
                account = account_manager.get_account(
                    player.account_name,
                    reload=not self._account_online(player.account_name))
                if account is not None and account.is_banned:
                    await player.disconnect(f"You are banned: {account.ban_reason}")
                    return False

            password = login.get('password', '')
            world3d = active_world3d(server)
            if world3d is not None and game_client:
                # Only a keyed digest, for pairing the 3D link (world3d.py).
                world3d.remember_login(player, password)
            if server.config.verify_login and account_manager:
                if not account_manager.verify_password(player.account_name, password):
                    await player.disconnect("Invalid password")
                    return False

            listserver = getattr(server, 'listserver', None)
            if server.config.verify_login and listserver:
                # The list server owns the verdict; it calls back into
                # Player.send_login() -> complete_login() when it answers.
                logger.debug(f"Requesting account verification from listserver for {player.account_name}")
                await listserver.verify_account(player, password)
                return True

            # A refusal inside complete_login has already disconnected; the
            # read loop then ends on the closed session.
            await self.complete_login()
            return True

        except asyncio.TimeoutError:
            logger.warning(f"Login timeout for {player.id}")
            return False
        except Exception as e:
            import traceback
            logger.error(f"Login error for {player.id}: {e}")
            logger.error(traceback.format_exc())
            return False

    async def complete_login(self) -> bool:
        """Send the login response, register the player and warp them in.

        Idempotent: a second call (list-server verification racing the local
        fallback) does nothing. Returns False when the login was refused.
        """
        player = self.player
        if player.logged_in:
            logger.debug(f"complete_login: player {player.id} already logged in")
            return True

        connection_type = player.connection_type
        is_rc = bool(connection_type & PLTYPE.ANYRC)
        is_nc = connection_type == PLTYPE.NC
        account_manager = getattr(player.server, 'account_manager', None)

        # Player.cpp:677-683: a banned account is refused before anything else.
        # handle_login checked the name from the wire already; checked again
        # because the list server may have replaced it (ServerList.cpp:779-780).
        if account_manager:
            account = account_manager.get_account(player.account_name)
            if account is not None and account.is_banned:
                await player.disconnect(f"You are banned: {account.ban_reason}")
                return False

        # Player.cpp:686-694 sends the same PLO_DISCMESSAGE to RC and NC.
        # Only decided here: the session is recorded after the double-login
        # check below (Player.cpp:718-742 precede the login record), because
        # a refused second login's cleanup would otherwise unregister state
        # keyed by account name that the live session still owns.
        if (is_rc or is_nc) and not player.server.control_login_allowed(player):
            logger.info(f"Refused {'RC' if is_rc else 'NC'} login for {player.account_name}")
            await player.disconnect("You do not have RC rights.")
            return False

        # Player.cpp:697-706: `onlystaff` turns away every non-staff login.
        # The reference tests it for client types only, because RC and NC are
        # staff-gated above already; here it holds for any connection type so
        # an odd login type cannot slip past it. Staff status is the account
        # name against the `staff` option (Server.cpp:1774), never the nickname.
        if (getattr(player.server.config, 'onlystaff', False) is True
                and not player.server.is_staff(player.account_name)):
            logger.info(f"Refused non-staff login for {player.account_name}: staff only")
            await player.disconnect("This server is currently restricted to staff only.")
            return False

        if not await self._resolve_double_login():
            return False

        if is_rc and not player.server.register_rc_session(player):
            logger.info(f"Refused RC login for {player.account_name}")
            await player.disconnect("You do not have RC rights.")
            return False
        if is_nc and not player.server.register_nc_session(player):
            logger.info(f"Refused NC login for {player.account_name}")
            await player.disconnect("You do not have RC rights.")
            return False

        # Player.cpp:666: the account is copied onto the connection only now,
        # after every refusal above, so a refused login never holds one.
        if account_manager:
            account = account_manager.get_account(player.account_name)
            if not account:
                account = account_manager.create_account(player.account_name)
            account_manager.load_player_from_account(player, account)
            player.admin_rights = account.admin_rights
            # From here the connection holds a copy of the account that its
            # disconnect would save; RC edits look it up (lookup.py).
            player.account_attached = True

        # GServer-v2/server/src/player/PlayerClient.cpp:453-471: whole days
        # truncate toward zero, and even capped deviation resets the clock.
        # PlayerClient only, so RC and NC logins leave the rating alone.
        if connection_type & PLTYPE.ANYCLIENT:
            now = int(time.time())
            days = int((now - player.last_spar_time) / 86400)
            if days != 0:
                player.elo_deviation = decay_deviation(player.elo_deviation, days)
                player.last_spar_time = now

        listserver = getattr(player.server, 'listserver', None)

        # The client reads the first frame as plain zlib, so the leading
        # packets have to ride in the login-response frame itself.
        # PlayerClient.cpp:487-492 (new tree): SERVERLISTCONNECTED when the
        # list server is up, then the reset, then the Stage-1 props.
        # PlayerRC.cpp:233-252: reset first, SERVERLISTCONNECTED after the
        # welcome text. PlayerNC.cpp:181-221 sends neither.
        connected = bool(listserver and listserver.connected)
        serverlist_connected = build_serverlist_connected() if connected else b''
        if connection_type & PLTYPE.ANYCLIENT:
            # Our 3D extension: the 3D client does not start its UDP link
            # without packet 190, so a 3D server always sends it to a game
            # client (no login type says "3D"). Unchanged with 3D off.
            if not connected and active_world3d(player.server) is not None:
                serverlist_connected = build_serverlist_connected()
            lead = serverlist_connected + build_clear_weapons()
            # PlayerClient.cpp:502-520: PLO_BIGMAP then PLO_MINIMAP follow
            # the reset when the option is exactly four comma tokens, for
            # clients from 2.1 on.
            if client_version(player) >= 2.1:
                for option, build in (('bigmap', build_bigmap),
                                      ('minimap', build_minimap)):
                    text = map_option_text(
                        getattr(player.server.config, option, ''))
                    if text is not None:
                        lead += build(text)
            # PlayerClient.cpp:522-529: the greeting after the maps. The RPG
            # window line is for clients from 2.1 (:522), the start message
            # (config/servermessage.html) and the bare server text go to
            # every client. See server_message.py.
            if client_version(player) >= 2.1:
                lead += build_rpg_window(rpg_window_text(
                    getattr(player.server.config, 'name', '')))
            lead += build_start_message(server_message_for(player.server))
            lead += build_empty_server_text()
            # PlayerClient.cpp:524-536: stage 0 ends with the staff guilds,
            # then (from 2.1) the status labels, both ahead of the props.
            lead += self._staff_guilds_packet()
            if client_version(player) >= 2.1:
                lead += build_status_list(player.server.config.playerlisticons)
        elif is_rc:
            lead = build_clear_weapons() + serverlist_connected
        else:
            lead = b''
        # Player.cpp:746-752 (origin/beta4): the PLO_KINGDOMSMODE /
        # PLO_NEWWORLDMODE announcement leads every login type (client, RC and
        # NC) where the reference puts PLO_SIGNATURE; `normal` sends neither.
        lead = build_server_mode(
            getattr(player.server, 'server_mode', 'normal')) + lead
        # Player.cpp:751-753: PLO_SIGNATURE (one GCHAR 73) goes out of the
        # shared login path for client, RC and NC, ahead of the mode packet.
        lead = build_signature() + lead

        await self.send_login_response(lead)

        player.logged_in = True
        player.login_time = time.time()
        logger.info(f"Player {player.id} logged in as {player.account_name}")

        # Registered only once logged_in is set: the server's disconnect path
        # calls remove_player only for logged-in players, so a failed
        # login-response send must not leave a ghost on the list server.
        if listserver:
            await listserver.add_player(player)

        if is_rc:
            await self.send_rc_login_sequence()
            return True
        if is_nc:
            return True

        for name, value in list(player.flags.items()):
            await player.send_raw(build_flag_set(name, value))
        for name, value in list(getattr(player.server, "server_flags", {}).items()):
            if player.server.flag_is_public(name):
                await player.send_raw(build_flag_set(name, value))

        gs2 = getattr(player.server, 'gs2_manager', None)
        if gs2 is not None:
            await gs2.announce_weapons(player)
            await self._grant_protected_weapons(player, gs2)

        config = player.server.config
        # Stage 4 before stage 5 (PlayerClient.cpp:618, :634): the RCs get
        # the join entry first, with the level to be entered, and the level
        # entry then sends the second one.
        rc_manager = getattr(player.server, 'rc_manager', None)
        if rc_manager:
            await rc_manager.notify_player_join(player, config.start_level)
        await player.warp(config.start_level, config.start_x, config.start_y)
        # PlayerClient.cpp:659: the first level is out; later entries skip
        # the first-load blank board and Z prop (PlayerClient.cpp:1465,1314).
        player.level_loaded = True

        # PlayerClient.cpp:449,659: a client counts as loaded, and so is saved
        # on disconnect, only once the login and first level have gone out.
        # RC and NC never reach this line and never save their own state.
        # An RC reset during the login (rc.py) blocks the save for good.
        player.account_loaded = not getattr(player, 'account_save_blocked', False)
        return True

    def _account_online(self, account_name: str) -> bool:
        """Whether another live connection already uses this account name."""
        player = self.player
        name = account_name.lower()
        return any(
            other is not player and other.connected
            and other.account_name.lower() == name
            for other in list(getattr(player.server, 'players', {}).values()))

    @staticmethod
    def _login_class(connection_type) -> int:
        """Player.cpp:725-726: clients, RCs and NCs are counted apart."""
        if connection_type & PLTYPE.ANYCLIENT:
            return 0
        return 1 if connection_type & PLTYPE.ANYRC else 2

    async def _resolve_double_login(self) -> bool:
        """Player.cpp:719-741: one live login per account and class.

        A same-class connection idle for more than 30 seconds is kicked;
        otherwise this login is refused. Before an older connection of the
        account is dropped (or once it is already closing) its state is
        written into the account and it is barred from saving again, so the
        state this login is about to load is the newest one and the older
        connection's late cleanup cannot roll it back.
        """
        player = self.player
        server = player.server
        name = player.account_name.lower()
        own_class = self._login_class(player.connection_type)
        account_manager = getattr(server, 'account_manager', None)

        def flush(other) -> None:
            if account_manager:
                account_manager.save_player(other)
            other.account_loaded = False

        for other in list(getattr(server, 'players', {}).values()):
            if other is player or other.account_name.lower() != name:
                continue
            if not other.connected:
                flush(other)
                continue
            if self._login_class(other.connection_type) != own_class:
                continue
            if time.time() - other.last_data_time > 30:
                flush(other)
                await other.disconnect("Someone else has logged into your account.")
                continue
            logger.info(f"Refused double login for {player.account_name}")
            await player.disconnect("Account is already in use.")
            return False
        return True

    async def _grant_protected_weapons(self, player: 'Player', gs2) -> None:
        """PlayerClient.cpp:605-610: every `protectedweapons` entry the account
        lacks is added and sent at login. Player::addWeapon(name) needs a
        weapon the server knows (Player.cpp:1103-1107), so an entry naming no
        weapon grants nothing; a built-in item weapon counts as known here
        because pygserver registers those on first use, not at boot."""
        from .items import DEFAULT_WEAPON_IDS
        owned = {name.lower() for name in player.weapons}
        for entry in getattr(player.server.config, 'protectedweapons', ()):
            script = gs2.get_weapon(entry)
            name = script.name if script is not None else (
                entry.lower() if entry.lower() in DEFAULT_WEAPON_IDS else None)
            if name is None or name.lower() in owned:
                continue
            owned.add(name.lower())
            player.add_weapon(name)
            await gs2.announce_weapon(player, name)

    def _staff_guilds_packet(self) -> bytes:
        # PlayerClient.cpp:526-529 / PlayerRC.cpp:256-259 (origin/beta4): the
        # `staffguilds` option split on ",", empty tokens dropped, each trimmed.
        # Never the `staff` account list.
        option = getattr(self.player.server.config, 'staffguilds', '') or ''
        guilds = [t.strip() for t in option.split(',') if t]
        return build_staff_guilds(guilds)

    async def send_rc_login_sequence(self):
        """Send the control-client welcome and current player roster."""
        player = self.player
        server = player.server
        manager = server.rc_manager

        await player.send_raw(build_rc_chat(f"Welcome to {server.config.name}."))
        # PlayerRC.cpp:259-270: staff guilds, status list, then the upload size.
        await player.send_raw(self._staff_guilds_packet())
        await player.send_raw(build_status_list(
            player.server.config.playerlisticons))
        await player.send_raw(build_rc_max_upload_filesize(
            manager.max_upload_size))

        for online_player in server.get_all_players():
            if (online_player.id != player.id
                    and online_player.connection_type & PLTYPE.ANYCLIENT):
                await player.send_raw(manager.build_add_player(online_player))

        await manager.broadcast_chat(
            f"New RC: {player.account_name}", exclude={player.id})

    async def send_login_response(self, lead: bytes = b''):
        """Send PLO_PLAYERPROPS with the player's initial state.

        `lead` is bundled ahead of the props in the same frame (see
        complete_login).
        """
        player = self.player
        logger.debug(f"Sending login response for player {player.id}")

        props = {
            PLPROP.NICKNAME: player.nickname,
            # MAXPOWER is FULL hearts on the wire (GServer-v2
            # PlayerProps.cpp:171-186, LevelItem.cpp:148-151); only CURPOWER
            # is in halves. Sending halves here doubled max hearts once the
            # client decoded it reference-correctly.
            PLPROP.MAXPOWER: int(player.max_hearts),
            PLPROP.CURPOWER: int(player.hearts * 2),
            PLPROP.RUPEESCOUNT: player.rupees,
            PLPROP.ARROWSCOUNT: player.arrows,
            PLPROP.BOMBSCOUNT: player.bombs,
            PLPROP.GLOVEPOWER: player.glove_power,
            # (power, image) rather than a bare power: the biased power+image
            # form is what carries the gear's sprite name to the client.
            PLPROP.SWORDPOWER: (player.sword_power, player.sword_image),
            PLPROP.SHIELDPOWER: (player.shield_power, player.shield_image),
            PLPROP.HEADIMAGE: player.head_image,
            PLPROP.BODYIMAGE: player.body_image,
            PLPROP.ACCOUNTNAME: player.account_name,
            PLPROP.COLORS: player.colors,
            PLPROP.MAGICPOINTS: player.mp,
            PLPROP.ALIGNMENT: player.ap,
            PLPROP.RATING: (player.elo_rating, player.elo_deviation),
        }

        await player.session.send_login_response(lead + build_player_props(props))
        # GServer-v2/server/src/player/Player.cpp:754-760 sends a bare
        # PLO_HASNPCSERVER only to game clients when an NPC server is present.
        # pygserver's serverside mode IS that NPC server (server.py
        # flag_is_public mirrors Server.cpp:1935 for the same reason).
        if (player.connection_type & PLTYPE.ANYCLIENT
                and getattr(player.server.config, 'serverside', False)):
            await player.send_raw(build_has_npc_server(True))
        logger.debug(f"Login response sent for player {player.id}")
