"""
pygserver.player_session - the socket/codec half of a player connection.

Everything that knows about bytes on the wire lives here: the asyncio stream
pair, the ServerCodec (whose key is set from the login packet), the inbound
packet-framing buffer and the connected flag. Player delegates its send_raw /
send_packet / disconnect to this and keeps no transport state of its own.
"""

import asyncio
import logging
import time
from typing import Optional, Union

from reborn_protocol.codec import Gen2Codec

from .protocol.codec import ServerCodec, PacketBuffer
from .protocol.session_codecs import (
    ServerGen2Codec,
    ServerGen3Codec,
    ServerGen4Codec,
    inflate_bundle,
)

logger = logging.getLogger(__name__)


class PlayerSession:
    """Transport for one connected client."""

    def __init__(self, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self.connected = True
        self.last_data_time = time.time()
        self.codec: Optional[Union[ServerCodec, Gen2Codec, ServerGen2Codec,
                                   ServerGen4Codec]] = None
        self.buffer = PacketBuffer()

    async def read(self, limit: int = 65536, timeout: Optional[float] = None) -> bytes:
        """Read raw bytes from the socket. Raises asyncio.TimeoutError."""
        if timeout is None:
            return await self.reader.read(limit)
        return await asyncio.wait_for(self.reader.read(limit), timeout=timeout)

    def start_codec(self, key: int = 0, generation: int = 5,
                    game_client: bool = False):
        """Create the codec selected by the connection's login generation.

        RC and NC sessions (generation 2, `game_client` False) keep the
        list-server style Gen2Codec they always had. A game client's GEN_2,
        GEN_3 and GEN_4 sessions (PlayerClient.cpp:300-339) get the
        server-direction codecs in protocol/session_codecs.py."""
        if generation == 2 and game_client:
            self.codec = ServerGen2Codec()
        elif generation == 2:
            self.codec = Gen2Codec()
        elif generation == 3 and game_client:
            self.codec = ServerGen3Codec(key)
        elif generation == 4 and game_client:
            self.codec = ServerGen4Codec(key)
        elif generation == 5:
            self.codec = ServerCodec(key)
        else:
            raise ValueError(f"Unsupported encryption generation: {generation}")
        return self.codec

    def decrypt_packet(self, packet: bytes) -> bytes:
        """The per-packet half of the GEN_3 cipher, applied to each packet
        after the bundle is split (IPacketHandler.h:337-339); identity for
        every other codec."""
        if isinstance(self.codec, ServerGen3Codec):
            return self.codec.decrypt_packet(packet)
        return packet

    def decode_login_frame(self, data: bytes) -> Optional[bytes]:
        """The login frame: zlib, or raw DEFLATE after a bad Adler-32
        (IPacketHandler.h:248, gs2lib CString.cpp:946-956), within the 64 KiB
        buffer. Marks the codec's plain first packet as consumed, as its own
        first decode would (reborn_protocol ServerCodec has no public setter)."""
        out = inflate_bundle(data) if data else None
        if out is not None and hasattr(self.codec, "_first_decode"):
            self.codec._first_decode = False
        return out

    def decode_packet(self, data: bytes) -> Optional[bytes]:
        """Decode one framed payload with the selected session codec."""
        if not self.codec:
            return None
        if isinstance(self.codec, Gen2Codec):
            return self.codec.recv_packet(data)
        return self.codec.decode_packet(data)

    async def send(self, data: bytes):
        """Encode and send one packet. Marks the session dead on a send error."""
        if not self.connected or not self.codec:
            return
        try:
            encoded = (self.codec.send_packet(data)
                       if isinstance(self.codec, Gen2Codec)
                       else self.codec.encode_packet(data))
            await self._write(encoded)
        except Exception as e:
            logger.error(f"Send error: {e}")
            self.connected = False

    async def send_login_response(self, data: bytes):
        """Send the one packet that is encoded as a login response.

        Unlike send(), a failure here propagates: the login flow treats it as a
        failed login rather than continuing with a half-initialised player.
        """
        encoded = (self.codec.send_packet(data)
                   if isinstance(self.codec, Gen2Codec)
                   else self.codec.encode_packet(data, is_login_response=True))
        await self._write(encoded)

    async def _write(self, encoded: bytes):
        """Record activity only after the encoded data is sent successfully."""
        self.writer.write(encoded)
        await self.writer.drain()
        self.last_data_time = time.time()

    async def close(self):
        """Close the socket, ignoring an already-broken connection."""
        self.connected = False
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass
