"""The server's packet reader and builder: the shared codec with the
reference server's integer semantics.

Every G-type helper here does what gs2lib's CString does at the commit
GServer-v2 origin/beta4 pins (gs2lib 9bc1a0fc, src/CString.cpp:1717-1863,
include/CString.h:331-370 and :443-466):

- A writer takes its argument as the C++ parameter type (unsigned char,
  unsigned short, unsigned int, unsigned long long), so a value first wraps to
  that width, then clamps to the encoding's maximum. A negative one-byte value
  therefore becomes 223, never a small wrapped number, and 256 becomes 0.
- readGChar/readGShort/readGInt/readGInt4 are signed with no clamp;
  readGUChar/readGUShort/readGUInt are the same value cast to unsigned;
  readGInt5 is unsigned 32-bit arithmetic.

The shared reborn_protocol codec clamps negatives to 0 instead, which is why
these methods are overridden.
"""

from reborn_protocol.codec import (
    PacketBuilder as SharedPacketBuilder,
    PacketReader as SharedPacketReader,
)

GCHAR_MAX = 223
GSHORT_MAX = 28767
GINT3_MAX = 3682399
GINT4_MAX = 471347295
GINT5_MAX = 0xFFFFFFFF


def _signed(value: int, bits: int) -> int:
    """Two's-complement truncation to a signed C integer of `bits` bits."""
    mask = (1 << bits) - 1
    value &= mask
    return value - (1 << bits) if value >> (bits - 1) else value


def int8(value: int) -> int:
    """`static_cast<int8_t>(value)`."""
    return _signed(int(value), 8)


def gchar_byte(value: int) -> int:
    """The wire byte CString::writeGChar emits for `value` (CString.cpp:1717):
    wrap to unsigned char, clamp to 223, add 32."""
    return min(int(value) & 0xFF, GCHAR_MAX) + 32


class PacketReader(SharedPacketReader):
    """Shared reader with the reference's signed and unsigned G-type reads."""

    def read_gchar(self) -> int:
        """readGUChar (CString.h:443): (byte - 32) as unsigned char, 0..255.
        Past the end the reference reads a zero byte (CString.cpp:293-299),
        which gives 224."""
        return (self.read_byte() - 32) & 0xFF

    read_unsigned_gchar = read_gchar

    def read_gchar_signed(self) -> int:
        """readGChar (CString.cpp:1818): (byte - 32) as signed char, so bytes
        0..31 and 160..255 are negative and 128..159 are 96..127."""
        return int8(self.read_byte() - 32)

    def read_pixel_coordinate(self) -> int:
        """PropertyPixelCoordinate::deserialize (PropertySerializers.cpp:418-426
        on origin/beta4): a GSHORT whose low bit is the sign and whose upper
        bits are the pixel magnitude."""
        raw = self.read_gshort() & 0xFFFF
        pixels = raw >> 1
        return -pixels if raw & 1 else pixels

    def read_gshort(self) -> int:
        """readGShort (CString.cpp:1826): signed, -4128..28767, no clamp."""
        # Divergence: codec.py consumes a truncated buffer; this reader
        # returns 0 and leaves the cursor where it was.
        if self.pos + 1 >= len(self.data):
            return 0
        b1 = self.data[self.pos] - 32
        b2 = self.data[self.pos + 1] - 32
        self.pos += 2
        return (b1 << 7) + b2

    def read_unsigned_gshort(self) -> int:
        """readGUShort (CString.h:448): readGShort cast to unsigned short."""
        return self.read_gshort() & 0xFFFF

    def read_gint3(self) -> int:
        """readGInt (CString.cpp:1836): signed, no clamp."""
        # Divergence: truncated input returns 0 without moving the cursor.
        if self.pos + 2 >= len(self.data):
            return 0
        b1 = self.data[self.pos] - 32
        b2 = self.data[self.pos + 1] - 32
        b3 = self.data[self.pos + 2] - 32
        self.pos += 3
        return (b1 << 14) + (b2 << 7) + b3

    def read_unsigned_gint3(self) -> int:
        """readGUInt (CString.h:453): readGInt cast to unsigned int."""
        return self.read_gint3() & 0xFFFFFFFF

    def read_gint4(self) -> int:
        """readGInt4 (CString.cpp:1844): signed, no clamp."""
        # Divergence: truncated input returns 0 without moving the cursor.
        if self.pos + 3 >= len(self.data):
            return 0
        b1 = self.data[self.pos] - 32
        b2 = self.data[self.pos + 1] - 32
        b3 = self.data[self.pos + 2] - 32
        b4 = self.data[self.pos + 3] - 32
        self.pos += 4
        return (b1 << 21) + (b2 << 14) + (b3 << 7) + b4

    def read_gint5(self) -> int:
        """readGInt5 (CString.cpp:1853): the lanes summed in unsigned 32-bit
        arithmetic, so the result wraps mod 2**32."""
        # Divergence: truncated input returns 0 without moving the cursor.
        if self.pos + 4 >= len(self.data):
            return 0
        b1 = self.data[self.pos] - 32
        b2 = self.data[self.pos + 1] - 32
        b3 = self.data[self.pos + 2] - 32
        b4 = self.data[self.pos + 3] - 32
        b5 = self.data[self.pos + 4] - 32
        self.pos += 5
        return ((b1 << 28) + (b2 << 21) + (b3 << 14) + (b4 << 7) + b5) & 0xFFFFFFFF

    def read_gstring_short(self) -> str:
        """readChars(readGUShort()): the length is unsigned."""
        return self.read_string(self.read_unsigned_gshort())

    def read_string(self, length: int) -> str:
        """Read a fixed-length string."""
        # Divergence: codec.py:149 clamps negative lengths to zero; this
        # reader preserves slicing and cursor movement for negative lengths.
        if self.pos + length > len(self.data):
            length = len(self.data) - self.pos
        data = self.data[self.pos:self.pos + length]
        self.pos += length
        return data.decode(self.encoding, errors="replace")

    def read_bytes(self, length: int) -> bytes:
        """Read raw bytes."""
        if self.pos + length > len(self.data):
            length = len(self.data) - self.pos
        data = self.data[self.pos:self.pos + length]
        self.pos += length
        return data

    def skip(self, count: int) -> None:
        """Skip bytes."""
        # Divergence: codec.py:196 caps the cursor at the buffer length; this
        # reader historically permits the cursor to move beyond either end.
        self.pos += count


class PacketBuilder(SharedPacketBuilder):
    """Shared builder with the reference's wrap-then-clamp G-type writes."""

    def __init__(self):
        super().__init__()
        self.data = self._data

    def write_gchar(self, value: int) -> "PacketBuilder":
        """CString::writeGChar (CString.cpp:1717): unsigned char, clamp 223."""
        self._data.append(gchar_byte(value))
        return self

    def write_gchar_signed(self, value: int) -> "PacketBuilder":
        """`>> (char)value` (CString.h:331): the same writeGChar, so -1..-32
        go out as 223 and the client cannot read a negative back."""
        return self.write_gchar(value)

    def write_gshort(self, value: int) -> "PacketBuilder":
        """CString::writeGShort (CString.cpp:1734): unsigned short, clamp
        28767; the low lane carries past 127 once the top lane is 223."""
        t = min(int(value) & 0xFFFF, GSHORT_MAX)
        high = min(t >> 7, 223)
        self._data.append(high + 32)
        self._data.append(t - (high << 7) + 32)
        return self

    def write_pixel_coordinate(self, pixels: int) -> "PacketBuilder":
        """PropertyPixelCoordinate::serialize (PropertySerializers.cpp:410-416
        on origin/beta4): sign in bit 0, magnitude above it, written with
        writeGShort."""
        pixels = (pixels + 32768) % 65536 - 32768  # int16_t
        raw = ((abs(pixels) << 1) & 0xFFFF) | (1 if pixels < 0 else 0)
        return self.write_gshort(raw)

    def write_gint3(self, value: int) -> "PacketBuilder":
        """CString::writeGInt (CString.cpp:1751): unsigned int, clamp 3682399."""
        t = min(int(value) & 0xFFFFFFFF, GINT3_MAX)
        b0 = min(t >> 14, 223)
        t -= b0 << 14
        b1 = min(t >> 7, 223)
        b2 = t - (b1 << 7)
        self._data.extend((b0 + 32, b1 + 32, b2 + 32))
        return self

    def write_gint4(self, value: int) -> "PacketBuilder":
        """CString::writeGInt4 (CString.cpp:1770): unsigned int, clamp
        471347295."""
        t = min(int(value) & 0xFFFFFFFF, GINT4_MAX)
        b0 = min(t >> 21, 223)
        t -= b0 << 21
        b1 = min(t >> 14, 223)
        t -= b1 << 14
        b2 = min(t >> 7, 223)
        b3 = t - (b2 << 7)
        self._data.extend((b0 + 32, b1 + 32, b2 + 32, b3 + 32))
        return self

    def write_gint5(self, value: int) -> "PacketBuilder":
        """CString::writeGInt5 (CString.cpp:1792): unsigned long long, clamp
        0xFFFFFFFF, so a negative value goes out as 0xFFFFFFFF."""
        t = min(int(value) & 0xFFFFFFFFFFFFFFFF, GINT5_MAX)
        self._data.extend((
            (t >> 28) + 32,
            ((t >> 21) & 0x7F) + 32,
            ((t >> 14) & 0x7F) + 32,
            ((t >> 7) & 0x7F) + 32,
            (t & 0x7F) + 32,
        ))
        return self

    def write_gstring(self, value: str) -> "PacketBuilder":
        """`>> (char)text.length() << text`: the length byte goes through
        writeGChar (wrap, clamp 223) and the whole text follows."""
        # Divergence from codec.py:313, which cuts the text to 223 bytes.
        encoded = value.encode("latin-1", errors="replace")
        self.write_gchar(len(encoded))
        self._data.extend(encoded)
        return self

    def write_gstring_short(self, value: str) -> "PacketBuilder":
        """`>> (short)text.length() << text`: writeGShort length (wrap, clamp
        28767), then the whole text."""
        # Divergence from codec.py:321, which cuts the text to 28767 bytes.
        encoded = value.encode("latin-1", errors="replace")
        self.write_gshort(len(encoded))
        self._data.extend(encoded)
        return self

    def write_newline(self) -> "PacketBuilder":
        """Write a packet terminator."""
        self._data.append(0x0A)
        return self
