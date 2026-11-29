"""
pygserver.listserver - List server client

Manages connection to the Reborn list server for:
- Server registration and discovery
- Account verification
- Player list synchronization
- Cross-server messaging
"""

import asyncio
import logging
import time
import socket as sock
from typing import Optional, TYPE_CHECKING
from reborn_protocol import (
    SVI, SVO, PLO, PLPROP, PLTYPE,
    Gen1Codec, Gen2Codec,
    CompressionType
)
# The server's codec, so `>> (char)text.length()` and readGUShort behave as
# in ServerList.cpp (wrap, then clamp at 223; unsigned reads).
from .world3d import active_world3d
from .protocol.packet_codec import PacketBuilder, PacketReader
from reborn_protocol.props import PLAYER_PROPS, encode_value


if TYPE_CHECKING:
    from .server import GameServer
    from .player import Player

logger = logging.getLogger(__name__)

APP_VERSION = "pygserver-0.1.0"

# Keep-alive tuning (mirrors GServer-v2 ServerList::doTimedEvents).
#
# SVI_PING from the list server is a latency probe, not a "are you there"
# check: it expects SVO_PING back and times the round trip. That means our
# existing _handle_ping() reply never originates traffic on its own, and a
# silently dropped NAT/TCP session (no RST, no FIN) never surfaces as a
# read() EOF either -- the server just believes it's registered forever and
# quietly falls off the public list. To catch that, we originate our own
# keep-alive every PING_INTERVAL seconds and force a reconnect if nothing at
# all has arrived from the list server in DEAD_CONNECTION_TIMEOUT seconds.
PING_INTERVAL = 60.0              # seconds between originated keep-alive pings
DEAD_CONNECTION_TIMEOUT = 300.0   # seconds of silence before forcing a reconnect


class ServerListClient:
    """
    List server client for server registration and account verification.

    Handles connection to listserver.graal.in for server discovery,
    account verification, and cross-server features.
    """

    def __init__(self, server: 'GameServer'):
        self.server = server
        self.config = server.config

        # Connection state
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self.connected = False

        # Reconnection backoff
        self.connection_attempts = 0
        self.next_connection_attempt = 0.0
        self.max_backoff = 300  # 5 minutes max

        # HQ level the list server last received (None until registered)
        self._hq_level_sent: Optional[int] = None

        # Keep-alive / dead-connection detection
        self.last_ping_time = 0.0
        self.last_data_time = 0.0

        # Codec for list server packets (Gen2: zlib compression, no encryption)
        self.codec = Gen2Codec()

        # Read buffer
        self.read_buffer = bytearray()

        # Task for main loop
        self._task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self):
        """Start the list server client."""
        if not self.config.enable_listserver:
            logger.info("List server disabled in configuration")
            return

        logger.info("Starting list server client")
        self._running = True
        self._task = asyncio.create_task(self._run())

    async def stop(self):
        """Stop the list server client."""
        logger.info("Stopping list server client")
        self._running = False

        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

        await self._disconnect()

    async def _run(self):
        """Main loop for list server client."""
        while self._running:
            try:
                # Try to connect if not connected
                if not self.connected:
                    current_time = time.time()
                    if current_time >= self.next_connection_attempt:
                        await self._connect()

                # Process incoming packets if connected
                if self.connected:
                    await self._receive_packets()
                    await self._check_keepalive()
                    if self.connected and self._hq_level_sent is not None:
                        await self._refresh_server_hq()

                # Small delay to prevent busy loop
                await asyncio.sleep(0.1)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in list server loop: {e}", exc_info=True)
                await self._disconnect()
                await asyncio.sleep(1)

    async def _connect(self):
        """Connect to the list server."""
        try:
            logger.info(f"Connecting to list server {self.config.listip}:{self.config.listport}")

            # Open TCP connection
            self.reader, self.writer = await asyncio.wait_for(
                asyncio.open_connection(self.config.listip, self.config.listport),
                timeout=10.0
            )

            self.connected = True
            self.connection_attempts = 0

            # Reset keep-alive timers so a fresh connection isn't immediately
            # flagged as stale and doesn't send its first ping right away.
            now = time.time()
            self.last_ping_time = now
            self.last_data_time = now

            # Get local and remote IPs
            sock_info = self.writer.get_extra_info('socket')
            local_ip = self.config.localip
            if local_ip == "AUTO" and sock_info:
                local_ip = sock_info.getsockname()[0]

            remote_ip = self.config.serverip
            if remote_ip == "AUTO" and sock_info:
                # Use the local IP we're connecting from
                local_ip = sock_info.getsockname()[0]
                # For external IP, use local IP as placeholder
                # (list server may update this via SetRemoteIp)
                remote_ip = local_ip

            logger.info(f"Connected to list server")

            # Send registration sequence
            await self._send_registration(local_ip, remote_ip)

        except Exception as e:
            logger.error(f"Failed to connect to list server: {e}")
            await self._schedule_reconnect()

    async def _disconnect(self):
        """Disconnect from list server."""
        if self.writer:
            try:
                self.writer.close()
                await self.writer.wait_closed()
            except:
                pass

        self.reader = None
        self.writer = None
        self.connected = False
        self.read_buffer.clear()

    async def _schedule_reconnect(self):
        """Schedule reconnection with exponential backoff."""
        if self.connection_attempts < 8:
            self.connection_attempts += 1

        # Exponential backoff with max of 300s
        wait_time = min(2 ** self.connection_attempts, self.max_backoff)
        # Add jitter
        import random
        wait_time += random.randint(0, 5)

        self.next_connection_attempt = time.time() + wait_time
        logger.info(f"Will retry connection in {wait_time} seconds")

    async def _check_keepalive(self):
        """Originate a keep-alive ping, and detect a dead connection.

        Called once per loop iteration while connected. A connection that's
        gone silent for DEAD_CONNECTION_TIMEOUT seconds is forced through
        the normal disconnect/reconnect path rather than left to rot.
        """
        if not self.connected:
            return

        now = time.time()

        if now - self.last_data_time >= DEAD_CONNECTION_TIMEOUT:
            logger.warning(
                f"No data from list server in over {DEAD_CONNECTION_TIMEOUT:.0f}s, "
                "assuming connection is dead and reconnecting"
            )
            await self._disconnect()
            await self._schedule_reconnect()
            return

        if now - self.last_ping_time >= PING_INTERVAL:
            await self._send_keepalive_ping()
            self.last_ping_time = now

    async def _send_keepalive_ping(self):
        """Send an originated keep-alive packet to the list server.

        We send SVO_SETIP rather than SVO_PING here: SVO_PING is the
        *response* to the list server's own SVI_PING and is used by it to
        measure round-trip latency, so sending one unprompted would be
        misleading. Re-announcing our advertised IP is a safe no-op that
        still counts as originated traffic, so a silently dropped NAT/TCP
        session gets caught by our own send failing (or by the dead-connection
        check above) instead of never being noticed.
        """
        packet = PacketBuilder()
        packet.write_gchar(SVO.SETIP)
        packet.write_gchar(len(self.config.serverip))
        packet.write_bytes(self.config.serverip.encode('latin1'))
        await self._send_packet(packet.build())

    async def _send_registration(self, local_ip: str, remote_ip: str):
        """Send initial registration packets to list server."""
        # Send REGISTERV3 with version using Gen1 codec (no compression, no encryption)
        gen1_codec = Gen1Codec()

        packet = PacketBuilder()
        packet.write_gchar(SVO.REGISTERV3)
        packet.write_string(APP_VERSION)
        await self._send_packet_raw(packet.build(), gen1_codec)

        # Switch to Gen2 codec for all subsequent packets (zlib compression, no encryption)
        self.codec = Gen2Codec()

        # Send HQ password
        packet = PacketBuilder()
        packet.write_gchar(SVO.SERVERHQPASS)
        packet.write_string(self.config.hq_password)
        await self._send_packet(packet.build())

        # Send NEWSERVER with full server info
        name = self._advertised_name()
        packet = PacketBuilder()
        packet.write_gchar(SVO.NEWSERVER)
        packet.write_gchar(len(name))
        packet.write_bytes(name.encode('latin1'))
        packet.write_gchar(len(self.config.description))
        packet.write_bytes(self.config.description.encode('latin1'))
        packet.write_gchar(len(self.config.language))
        packet.write_bytes(self.config.language.encode('latin1'))
        packet.write_gchar(len(APP_VERSION))
        packet.write_bytes(APP_VERSION.encode('latin1'))
        packet.write_gchar(len(self.config.url))
        packet.write_bytes(self.config.url.encode('latin1'))
        packet.write_gchar(len(remote_ip))
        packet.write_bytes(remote_ip.encode('latin1'))
        packet.write_gchar(len(str(self.config.port)))
        packet.write_bytes(str(self.config.port).encode('latin1'))
        packet.write_gchar(len(local_ip))
        packet.write_bytes(local_ip.encode('latin1'))
        await self._send_packet(packet.build())

        # Send HQ level
        await self._send_hq_level()

        # Send version config (allowed versions) - must match C++ server format
        packet = PacketBuilder()
        packet.write_gchar(SVO.SENDTEXT)
        # Every entry is a client version string from the reference version
        # table (gs2lib src/IUtil.cpp:59-132 at the pinned 9bc1a0fc).
        versions = "GNW22122,GNW01113,GNW03014,GNW14015,GNW28015,G3D16053,G3D22067,G3D14097,G3D3007A,G3D2505C,G3D0311C,G3D0511C"
        packet.write_string(f"Listserver,settings,allowedversions,{versions}")
        await self._send_packet(packet.build())

        # Send player list
        await self.send_players()

    def _serves_3d(self) -> bool:
        return active_world3d(self.server) is not None

    def _advertised_name(self) -> str:
        """The list entry name. A server with our 3D side on is a "3 " entry,
        the prefix the 3D clients pick their servers by; in `onlystaff` mode
        (HQ level 0, ServerList.cpp:276-279) it keeps the plain name."""
        name = self.config.name
        if getattr(self.config, 'onlystaff', False) is True:
            return name
        return "3 " + name if self._serves_3d() else name

    def _effective_hq_level(self) -> int:
        """ServerList.cpp:276-279: `onlystaff` reports HQ level 0. A 3D
        server (our extension) reports HQ level 4."""
        if getattr(self.config, 'onlystaff', False) is True:
            return 0
        if self._serves_3d():
            return 4
        return self.config.hq_level

    async def _send_hq_level(self):
        """Send SVO_SERVERHQLEVEL and remember what the list server now holds."""
        level = self._effective_hq_level()
        packet = PacketBuilder()
        packet.write_gchar(SVO.SERVERHQLEVEL)
        packet.write_gchar(level)
        await self._send_packet(packet.build())
        self._hq_level_sent = level

    async def _refresh_server_hq(self):
        """Server.cpp:673-674 re-sends the HQ pair after every settings reload so
        a changed `onlystaff` reaches the list server. Here the loop compares
        the level it last sent, which also covers an RC option edit."""
        if self._effective_hq_level() == self._hq_level_sent:
            return
        packet = PacketBuilder()
        packet.write_gchar(SVO.SERVERHQPASS)
        packet.write_string(self.config.hq_password)
        await self._send_packet(packet.build())
        await self._send_hq_level()

    async def _send_packet(self, data: bytes):
        """Send a packet to the list server."""
        await self._send_packet_raw(data, self.codec)

    async def _send_packet_raw(self, data: bytes, codec):
        """Send a raw packet with specified codec (Gen1Codec or Gen2Codec)."""
        if not self.connected or not self.writer:
            return

        try:
            # Ensure packet ends with newline
            if not data.endswith(b'\n'):
                data += b'\n'

            # Debug: Log packet before encoding
            logger.debug(f"Sending packet (raw): {data.hex()} | ASCII: {data!r}")

            # Encode packet (send_packet includes length prefix)
            encoded = codec.send_packet(data)

            # Debug: Log packet after encoding
            logger.debug(f"Sending packet (encoded): {encoded.hex()} | Length: {len(encoded)} bytes")

            # Send the encoded packet (already has length prefix)
            self.writer.write(encoded)
            await self.writer.drain()

        except Exception as e:
            logger.error(f"Failed to send packet to list server: {e}")
            await self._disconnect()
            await self._schedule_reconnect()

    async def _receive_packets(self):
        """Receive and process packets from list server."""
        if not self.connected or not self.reader:
            return

        try:
            # Read data with longer timeout to allow for slow responses
            data = await asyncio.wait_for(self.reader.read(4096), timeout=0.5)

            if not data:
                # Connection closed
                logger.warning("List server closed connection")
                logger.debug(f"Read buffer at disconnect: {self.read_buffer.hex() if self.read_buffer else '(empty)'}")
                await self._disconnect()
                await self._schedule_reconnect()
                return

            # Any inbound bytes count as proof the connection is alive, even
            # before we've reassembled a full packet.
            self.last_data_time = time.time()

            # Debug: Log received data
            logger.debug(f"Received data: {data.hex()} | Length: {len(data)} bytes | ASCII: {data!r}")

            self.read_buffer.extend(data)

            # Process complete packets
            while len(self.read_buffer) >= 2:
                # Read packet length
                packet_len = int.from_bytes(self.read_buffer[:2], 'big')

                logger.debug(f"Packet length from header: {packet_len}, buffer size: {len(self.read_buffer)}")

                # Check if we have the full packet
                if len(self.read_buffer) < packet_len + 2:
                    break

                # Extract packet data (without length prefix)
                packet_data = bytes(self.read_buffer[2:packet_len + 2])
                self.read_buffer = self.read_buffer[packet_len + 2:]

                logger.debug(f"Processing packet (encoded): {packet_data.hex()}")

                # Decode packet (recv_packet expects data without length prefix)
                decoded = self.codec.recv_packet(packet_data)

                decoded_hex = decoded.hex() if decoded else '(failed)'
                decoded_repr = repr(decoded) if decoded else '(failed)'
                logger.debug(f"Decoded packet: {decoded_hex} | ASCII: {decoded_repr}")

                # Process packet
                if decoded:
                    await self._handle_packet(decoded)

        except asyncio.TimeoutError:
            # No data available, that's fine
            pass
        except Exception as e:
            logger.error(f"Error receiving packets: {e}", exc_info=True)
            await self._disconnect()
            await self._schedule_reconnect()

    async def _handle_packet(self, data: bytes):
        """Handle an incoming packet from list server."""
        # Listserver packets are newline-delimited within the decompressed buffer
        # Split by newlines and process each line as a separate packet
        lines = data.split(b'\n')

        for line in lines:
            if not line:
                continue

            reader = PacketReader(line)

            # Read packet ID
            packet_id = reader.read_gchar()
            logger.debug(f"Processing packet ID: {packet_id} (SVI enum)")

            try:
                if packet_id == SVI.PING:
                    await self._handle_ping()
                elif packet_id == SVI.ERRMSG:
                    await self._handle_error(reader)
                elif packet_id == SVI.VERIACC2:
                    await self._handle_verify_account(reader)
                elif packet_id == SVI.SENDTEXT:
                    await self._handle_send_text(reader)
                elif packet_id == SVI.SERVERINFO:
                    await self._handle_server_info(reader)
                elif packet_id == SVI.VERSIONOLD:
                    logger.warning("List server reports this server version is old")
                elif packet_id == SVI.VERSIONCURRENT:
                    # Server version is current, no message needed
                    pass
                else:
                    logger.debug(f"Unhandled list server packet: {packet_id}")

            except Exception as e:
                logger.error(f"Error handling packet {packet_id}: {e}", exc_info=True)

    async def _handle_ping(self):
        """Respond to list server ping."""
        packet = PacketBuilder()
        packet.write_gchar(SVO.PING)
        await self._send_packet(packet.build())

    async def _handle_error(self, reader: PacketReader):
        """Handle error message from list server."""
        remaining = reader.remaining()
        message = remaining.decode('latin1', errors='ignore').strip()
        logger.error(f"List server error: {message}")

    async def _handle_verify_account(self, reader: PacketReader):
        """Handle account verification response."""
        account = reader.read_gstring()
        player_id = reader.read_unsigned_gshort()
        player_type = reader.read_gchar()
        message = reader.remaining().decode('latin1', errors='ignore')

        # Find the player
        player = self.server.players.get(player_id)
        if not player:
            return

        # Set account name from list server
        player.account_name = account

        if message != "SUCCESS":
            # Login failed
            logger.info(f"Login failed for {account}: {message}")
            # Send disconnect message
            packet = PacketBuilder()
            packet.write_gchar(PLO.DISCMESSAGE)
            packet.write_string(message)
            await player.send_packet(packet.build())
            # ServerList.cpp:783-787: refused here, before the account is
            # loaded, so this connection never saves one (account_loaded).
            await player.disconnect()
        else:
            # Login successful
            logger.info(f"Login verified for {account}")
            # Send login data to player
            await player.send_login()

    async def _handle_send_text(self, reader: PacketReader):
        """Handle text/command from list server."""
        remaining = reader.remaining()
        text = remaining.decode('latin1', errors='ignore').strip()
        logger.debug(f"List server text: {text}")

        # Parse comma-separated tokens
        parts = text.split(',')
        if len(parts) < 2:
            return

        if parts[0] == "Listserver" and len(parts) >= 3:
            if parts[1] == "SetRemoteIp":
                remote_ip = parts[2]
                logger.info(f"List server identified remote IP as: {remote_ip}")
                # Store for future use
                self.server.remote_ip = remote_ip

    async def _handle_server_info(self, reader: PacketReader):
        """Handle SVI_SERVERINFO - reply to our SVO_SERVERINFO serverwarp query.

        Format (ServerList.cpp msgSVI_SERVERINFO): {GUSHORT player id}{raw
        serverpacket}. Relayed to the requesting player verbatim as
        PLO_SERVERWARP - we don't parse serverpacket ourselves, same as
        GServer-v2.
        """
        player_id = reader.read_unsigned_gshort()
        serverpacket = reader.remaining()

        # Game clients only; RC/NC never get it (ServerList.cpp:966-975).
        player = self.server.players.get(player_id)
        if not player or not (player.connection_type & PLTYPE.ANYCLIENT):
            return

        packet = PacketBuilder().write_gchar(PLO.SERVERWARP).write_bytes(serverpacket)
        await player.send_raw(packet.build())

    async def request_server_info(self, player_id: int, server_name: str):
        """Send SVO_SERVERINFO - forward a PLI_SERVERWARP request.

        Format (PlayerClientPackets.cpp msgPLI_SERVERWARP): {GUSHORT player
        id}{raw server name}. The list server answers (if at all) with
        SVI_SERVERINFO, handled above.
        """
        packet = PacketBuilder()
        packet.write_gchar(SVO.SERVERINFO)
        packet.write_gshort(player_id)
        packet.write_bytes(server_name.encode('latin-1', errors='replace'))
        await self._send_packet(packet.build())

    async def send_players(self):
        """Send current player list to list server.

        The filter is `logged_in`: `player.loaded` never existed on Player, so
        this raised AttributeError on the first player. It went unnoticed
        because it only fires on a (re)connection made while somebody is
        already online - at startup the loop body never runs - and _connect()'s
        broad `except Exception` then swallowed it and logged the mismatch as
        "Failed to connect to list server".
        """
        if not self.connected:
            return

        # Clear player list
        packet = PacketBuilder()
        packet.write_gchar(SVO.SETPLYR)
        await self._send_packet(packet.build())

        # Add each player
        for player in list(self.server.players.values()):
            if player.logged_in:
                await self.add_player(player)

    async def add_player(self, player: 'Player'):
        """Add a player to the list server.

        Format (graal-serverlist ServerConnection::msgSVI_PLYRADD, new_protocol
        branch, server/src/ServerConnection.cpp:935): {GUSHORT player id}
        {GUCHAR client type}{raw PlayerProp stream}, which the list server hands
        to ServerPlayer::setProps - a prop-by-prop reader, so this subset does not
        have to be in ascending id order the way a client-facing packet does.
        Widths come from the shared descriptor table; PLPROP_IPADDR in particular
        is a GBYTE5 there (ServerPlayer.cpp:60 reads it with readGInt5), not the
        single byte this used to write.
        """
        if not self.connected:
            return

        packet = PacketBuilder()
        packet.write_gchar(SVO.PLYRADD)
        packet.write_gshort(player.id)
        packet.write_gchar(player.connection_type)

        for prop_id, value in (
            (PLPROP.ACCOUNTNAME, player.account_name),
            (PLPROP.NICKNAME, player.nickname),
            (PLPROP.CURLEVEL, player.level.name if player.level else ""),
            # ServerList.cpp:344-345: the player's own X and Y props, which the
            # reference stores as level-local pixels (PlayerProps.cpp:466-502).
            # player.x / player.y are those level-local axes; absolute_position
            # would add the attached NPC's position on top.
            (PLPROP.X, player.x),
            (PLPROP.Y, player.y),
            (PLPROP.ALIGNMENT, getattr(player, 'ap', 0)),
            (PLPROP.IPADDR, 0),  # 0, not the real IP, for privacy
        ):
            packet.write_gchar(prop_id)
            packet.write_bytes(encode_value(PLAYER_PROPS[prop_id], value))

        await self._send_packet(packet.build())

    async def remove_player(self, player: 'Player'):
        """Remove a player from the list server."""
        if not self.connected:
            return

        packet = PacketBuilder()
        packet.write_gchar(SVO.PLYRREM)
        packet.write_gshort(player.id)
        await self._send_packet(packet.build())

    async def verify_account(self, player: 'Player', password: str, identity: str = ""):
        """Request account verification from list server."""
        if not self.connected:
            # If not connected to list server, just send login directly
            await player.send_login()
            return

        packet = PacketBuilder()
        packet.write_gchar(SVO.VERIACC2)
        packet.write_gchar(len(player.account_name))
        packet.write_bytes(player.account_name.encode('latin1'))
        packet.write_gchar(len(password))
        packet.write_bytes(password.encode('latin1'))
        packet.write_gshort(player.id)
        packet.write_gchar(player.connection_type)
        packet.write_gshort(len(identity))
        packet.write_bytes(identity.encode('latin1'))
        await self._send_packet(packet.build())
