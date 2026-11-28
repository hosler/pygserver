"""
pygserver.protocol.session_codecs - server-direction codecs for the older
game-client cipher generations.

reborn_protocol carries ServerCodec (GEN_5, server direction), Gen2Codec (the
list-server one, also used for RC/NC) and the client-direction Gen3Codec /
Gen4Codec. A game server needs the mirror image of the last two: what the
client encodes, the server decodes. Each class here has the
`decode_packet` / `encode_packet` pair PlayerSession calls on ServerCodec,
plus `decrypt_packet`, the per-packet step after the bundle is split.

GEN_2 (type-0 login with a known token): zlib bundle, no cipher.
  in: IPacketHandler.h:240-246; out: gs2lib CFileQueue.cpp:220-243.
GEN_3 (type-0 login with a key byte): zlib bundle in, then ONE byte removed
  from each newline-split packet (IPacketHandler.h:247-252, :337-339;
  gs2lib CEncryption.cpp:55-66). Out is plain zlib: the GEN_3 send arm
  never encrypts (CFileQueue.cpp:220-243), and the output codec is only
  switched for GEN_4 and up (PlayerClient.cpp:338-339).
GEN_4 (type-4 login): the bundle is XORed on its first 4 groups and bz2
  compressed, both directions, no compression-type byte
  (IPacketHandler.h:253-260; CFileQueue.cpp:246-264).

Inbound bundles inflate into at most 65536 bytes, the reference's buffer
(zuncompress2I / bzuncompressI default buffSize, gs2lib CString.h:174,177);
a bundle that is larger or does not decode yields None rather than raising.

These belong next to ServerCodec in reborn_protocol; they live here until
that library grows them.
"""

import bz2
import logging
import struct
import zlib
from typing import Optional

from reborn_protocol.encryption import CompressionType, RebornEncryption

logger = logging.getLogger(__name__)

# CFileQueue.cpp:230-235 / :252-256: a compressed GEN_2/3/4 bundle above
# 65533 bytes is tossed, not sent.
MAX_OLD_GENERATION_BUNDLE = 0xFFFD

# CString.h:174,177: the inflate buffer; more output is an error there.
MAX_INBOUND_BUNDLE = 65536

# gs2lib CEncryption.cpp:24 (ITERATOR_START for GEN_3) and :57-59.
GEN3_ITERATOR_START = 0x04A80B38
GEN3_MULTIPLIER = 0x8088405


def inflate_bundle(data: bytes) -> Optional[bytes]:
    """CString::zuncompress2 (gs2lib CString.cpp:936-985): zlib, and on a
    data error (the 2.x client's bad Adler-32) raw DEFLATE of everything after
    the two header bytes. None when neither decodes within the buffer."""
    inflater = zlib.decompressobj()
    try:
        out = inflater.decompress(data, MAX_INBOUND_BUNDLE)
        if inflater.unconsumed_tail:
            return None  # Z_BUF_ERROR: larger than the buffer
        if inflater.eof:
            return out
    except zlib.error:
        pass
    raw = zlib.decompressobj(-zlib.MAX_WBITS)
    try:
        out = raw.decompress(data[2:], MAX_INBOUND_BUNDLE)
    except zlib.error:
        return None
    if raw.unconsumed_tail or not raw.eof:
        return None
    return out


def bunzip_bundle(data: bytes) -> Optional[bytes]:
    """CString::bzuncompress into the same 65536-byte buffer."""
    inflater = bz2.BZ2Decompressor()
    try:
        out = inflater.decompress(data, MAX_INBOUND_BUNDLE)
    except (OSError, ValueError, EOFError):
        return None
    if not inflater.eof:
        return None  # truncated, or more output than the buffer holds
    return out


def _frame(payload: bytes, generation: int) -> bytes:
    """[u16 BE length][payload]; an oversize bundle is tossed (b"")."""
    if len(payload) > MAX_OLD_GENERATION_BUNDLE:
        logger.warning("dropping oversize GEN_%d bundle (%d bytes > %d)",
                       generation, len(payload), MAX_OLD_GENERATION_BUNDLE)
        return b""
    return struct.pack('>H', len(payload)) + payload


class ServerGen2Codec:
    """GEN_2 game-client session: zlib only, both directions."""

    generation = 2

    def decode_packet(self, data: bytes) -> Optional[bytes]:
        if not data:
            return None
        return inflate_bundle(data)

    def encode_packet(self, data: bytes, is_login_response: bool = False) -> bytes:
        """CFileQueue.cpp:220-243. The login response is no different."""
        return _frame(zlib.compress(data), self.generation)

    def decrypt_packet(self, packet: bytes) -> bytes:
        """No per-packet cipher in GEN_2 (CEncryption.cpp:49-51)."""
        return packet


class ServerGen3Codec(ServerGen2Codec):
    """GEN_3 game-client session: GEN_2 framing plus the per-packet byte
    removal (CEncryption::decrypt GEN_3 arm, CEncryption.cpp:55-66)."""

    generation = 3

    def __init__(self, key: int = 0):
        self.set_key(key)

    def set_key(self, key: int) -> None:
        """CEncryption::reset (CEncryption.cpp:36-41)."""
        self.key = key & 0xFF
        self.iterator = GEN3_ITERATOR_START

    def decrypt_packet(self, packet: bytes) -> bytes:
        """Advance the iterator and drop the byte at
        (iterator & 0xFFFF) % len. `packet` is one packet without its
        newline; an empty one is returned as is without advancing
        (CEncryption.cpp:44-46)."""
        if not packet:
            return packet
        self.iterator = (self.iterator * GEN3_MULTIPLIER + self.key) & 0xFFFFFFFF
        pos = (self.iterator & 0xFFFF) % len(packet)
        return packet[:pos] + packet[pos + 1:]


class ServerGen4Codec:
    """GEN_4 game-client session: bz2 and the GEN_5 XOR cipher capped at 4
    groups, both directions, no compression-type byte. Each direction keeps
    its own cipher state: the reference's input Encryption and the file
    queue's output codec, both reset with the login key
    (PlayerClient.cpp:335-339)."""

    generation = 4

    def __init__(self, key: int = 0):
        self.key = key
        self.in_codec = RebornEncryption(key)
        self.out_codec = RebornEncryption(key)

    def set_key(self, key: int) -> None:
        self.key = key
        self.in_codec.reset(key)
        self.out_codec.reset(key)

    def decode_packet(self, data: bytes) -> Optional[bytes]:
        """IPacketHandler.h:253-260: decrypt (BZ2 limit), then bunzip."""
        if not data:
            return None
        self.in_codec.limit_from_type(CompressionType.BZ2)
        return bunzip_bundle(self.in_codec.decrypt(data))

    def encode_packet(self, data: bytes, is_login_response: bool = False) -> bytes:
        """CFileQueue.cpp:246-264. The login response is no exception: the
        output codec is GEN_4 from the login packet on (PlayerClient.cpp:
        338-339 runs before sendLogin). An oversize bundle is tossed before
        the cipher runs, so the output state does not advance for it."""
        compressed = bz2.compress(data)
        if len(compressed) > MAX_OLD_GENERATION_BUNDLE:
            return _frame(compressed, self.generation)
        self.out_codec.limit_from_type(CompressionType.BZ2)
        return _frame(self.out_codec.encrypt(compressed), self.generation)

    def decrypt_packet(self, packet: bytes) -> bytes:
        return packet


__all__ = [
    "MAX_INBOUND_BUNDLE", "MAX_OLD_GENERATION_BUNDLE", "ServerGen2Codec",
    "ServerGen3Codec", "ServerGen4Codec", "bunzip_bundle", "inflate_bundle",
]
