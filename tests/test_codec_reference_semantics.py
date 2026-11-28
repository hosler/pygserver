"""The server codec's G-type helpers against gs2lib's CString.

Reference: gs2lib 9bc1a0fc (the commit GServer-v2 origin/beta4 pins),
src/CString.cpp:1717-1863 and include/CString.h:331-370, :443-466. Every
writer takes its value as the C++ parameter type (unsigned char / short /
int / long long), so it wraps to that width first and then clamps; the
readers are signed except readGInt5 and the readGU* casts.

The property tests prove that the previous helpers and the new ones agree on
every value the previous helpers already encoded correctly; the byte-exact
tests pin the out-of-range cases to values worked out from the C++ above.
"""

import pytest
from hypothesis import given, strategies as st

from pygserver.protocol.packet_codec import PacketBuilder, PacketReader, int8


# --- The helpers as they were before this change (packet_codec.py and the
# --- shared reborn_protocol codec they inherited from).

def old_write_gchar(value):
    return bytes([(value + 32) & 0xFF])


def old_write_gshort(value):
    return bytes([((value >> 7) + 32) & 0xFF, ((value & 0x7F) + 32) & 0xFF])


def old_write_gint3(value):
    return bytes([((value >> 14) + 32) & 0xFF,
                  (((value >> 7) & 0x7F) + 32) & 0xFF,
                  ((value & 0x7F) + 32) & 0xFF])


def old_write_gint5(value):
    return bytes([((value >> 28) + 32) & 0xFF]
                 + [(((value >> shift) & 0x7F) + 32) & 0xFF
                    for shift in (21, 14, 7, 0)])


def old_read_gchar(data):
    return max(0, data[0] - 32)


def old_read_gchar_signed(data):
    return data[0] - 32


def old_read_gint5(data):
    b = [x - 32 for x in data]
    return (b[0] << 28) | (b[1] << 21) | (b[2] << 14) | (b[3] << 7) | b[4]


def write(method, value):
    return getattr(PacketBuilder(), method)(value).build()


def read(method, data):
    return getattr(PacketReader(bytes(data)), method)()


# --- In range: nothing moved.

@given(st.integers(0, 223))
def test_gchar_writer_unchanged_in_range(value):
    assert write("write_gchar", value) == old_write_gchar(value)
    assert write("write_gchar_signed", value) == old_write_gchar(value)


@given(st.integers(0, 28671))   # 28672..28767 wrapped the top lane before
def test_gshort_writer_unchanged_in_range(value):
    assert write("write_gshort", value) == old_write_gshort(value)


@given(st.integers(0, 3670015))  # 3670016..3682399 wrapped the top lane
def test_gint3_writer_unchanged_in_range(value):
    assert write("write_gint3", value) == old_write_gint3(value)


@given(st.integers(0, 471347295))
def test_gint4_writer_unchanged_in_range(value):
    from reborn_protocol.codec import PacketBuilder as SharedBuilder
    assert write("write_gint4", value) == SharedBuilder().write_gint4(value).build()


@given(st.integers(0, 0xFFFFFFFF))
def test_gint5_writer_unchanged_in_range(value):
    assert write("write_gint5", value) == old_write_gint5(value)


@given(st.integers(32, 255))
def test_unsigned_gchar_reader_unchanged_in_range(byte):
    assert read("read_gchar", [byte]) == old_read_gchar([byte])


@given(st.integers(32, 159))
def test_signed_gchar_reader_unchanged_in_range(byte):
    assert read("read_gchar_signed", [byte]) == old_read_gchar_signed([byte])


@given(st.integers(32, 47), st.lists(st.integers(32, 159), min_size=4, max_size=4))
def test_gint5_reader_unchanged_in_range(top, lanes):
    data = [top] + lanes
    assert read("read_gint5", data) == old_read_gint5(data)


@given(st.lists(st.integers(32, 255), min_size=4, max_size=4))
def test_gint4_reader_unchanged_for_non_negative_lanes(data):
    from reborn_protocol.codec import PacketReader as SharedReader
    assert read("read_gint4", data) == SharedReader(bytes(data)).read_gint4()


# --- Whole integer range: the reference's wrap-then-clamp.

@given(st.integers(-(1 << 70), 1 << 70))
def test_gchar_round_trip_is_wrap_then_clamp(value):
    data = write("write_gchar", value)
    assert read("read_gchar", data) == min(value & 0xFF, 223)


@given(st.integers(-(1 << 70), 1 << 70))
def test_gshort_round_trip_is_wrap_then_clamp(value):
    data = write("write_gshort", value)
    assert read("read_unsigned_gshort", data) == min(value & 0xFFFF, 28767)


@given(st.integers(-(1 << 70), 1 << 70))
def test_gint3_round_trip_is_wrap_then_clamp(value):
    data = write("write_gint3", value)
    assert read("read_unsigned_gint3", data) == min(value & 0xFFFFFFFF, 3682399)


@given(st.integers(-(1 << 70), 1 << 70))
def test_gint4_round_trip_is_wrap_then_clamp(value):
    data = write("write_gint4", value)
    assert read("read_gint4", data) == min(value & 0xFFFFFFFF, 471347295)


@given(st.integers(-(1 << 70), 1 << 70))
def test_gint5_round_trip_is_wrap_then_clamp(value):
    data = write("write_gint5", value)
    assert read("read_gint5", data) == min(value & 0xFFFFFFFFFFFFFFFF, 0xFFFFFFFF)


@pytest.mark.parametrize("method", ["write_gchar", "write_gshort", "write_gint3",
                                    "write_gint4", "write_gint5"])
@given(value=st.integers(-(1 << 70), 1 << 70))
def test_no_writer_emits_a_control_byte(method, value):
    assert min(write(method, value)) >= 32


# --- Out of range: byte-exact against the C++.

@pytest.mark.parametrize(("method", "value", "expected"), [
    # writeGChar(unsigned char): min(v mod 256, 223) + 32.
    ("write_gchar", -1, b"\xff"),
    ("write_gchar", -32, b"\xff"),
    ("write_gchar", -100, bytes([156 + 32])),
    ("write_gchar", -256, b" "),
    ("write_gchar", 224, b"\xff"),
    ("write_gchar", 234, b"\xff"),       # never the 0x0A terminator
    ("write_gchar", 255, b"\xff"),
    ("write_gchar", 256, b" "),
    ("write_gchar", 300, bytes([44 + 32])),
    ("write_gchar_signed", -1, b"\xff"),
    # writeGShort(unsigned short): clamp 28767, top lane capped at 223 and
    # the low lane takes the rest.
    ("write_gshort", -1, b"\xff\xff"),
    ("write_gshort", 28671, bytes([255, 127 + 32])),
    ("write_gshort", 28672, bytes([255, 128 + 32])),
    ("write_gshort", 28767, b"\xff\xff"),
    ("write_gshort", 28768, b"\xff\xff"),
    ("write_gshort", 65536, b"  "),
    ("write_gshort", 70000, bytes([34 + 32, 112 + 32])),
    # writeGInt(unsigned int): clamp 3682399.
    ("write_gint3", -1, b"\xff\xff\xff"),
    ("write_gint3", 3670016, bytes([255, 128 + 32, 32])),
    ("write_gint3", 3682399, b"\xff\xff\xff"),
    ("write_gint3", 3682400, b"\xff\xff\xff"),
    ("write_gint3", 1 << 32, b"   "),
    # writeGInt4(unsigned int): clamp 471347295.
    ("write_gint4", -1, b"\xff\xff\xff\xff"),
    ("write_gint4", 471347296, b"\xff\xff\xff\xff"),
    ("write_gint4", 1 << 32, b"    "),
    # writeGInt5(unsigned long long): clamp 0xFFFFFFFF.
    ("write_gint5", -1, bytes([15 + 32, 159, 159, 159, 159])),
    ("write_gint5", 1 << 32, bytes([15 + 32, 159, 159, 159, 159])),
])
def test_out_of_range_writes_match_the_reference(method, value, expected):
    assert write(method, value) == expected


@pytest.mark.parametrize(("method", "data", "expected"), [
    # readGChar: (char)(byte - 32).
    ("read_gchar_signed", [0x00], -32),
    ("read_gchar_signed", [0x1F], -1),
    ("read_gchar_signed", [0x9F], 127),
    ("read_gchar_signed", [0xA0], -128),
    ("read_gchar_signed", [0xFF], -33),
    ("read_gchar_signed", [], -32),      # CString::read zero-fills past the end
    # readGUChar: (unsigned char)readGChar().
    ("read_gchar", [0x00], 224),
    ("read_gchar", [0x1F], 255),
    ("read_gchar", [0xFF], 223),
    ("read_gchar", [], 224),
    ("read_unsigned_gchar", [0x00], 224),
    # readGShort / readGUShort: (b0 << 7) + b1 - 0x1020.
    ("read_gshort", [0, 0], -4128),
    ("read_unsigned_gshort", [0, 0], 61408),
    ("read_gshort", [255, 255], 28767),
    # readGInt / readGUInt: ... - 0x81020.
    ("read_gint3", [0, 0, 0], -0x81020),
    ("read_unsigned_gint3", [0, 0, 0], (1 << 32) - 0x81020),
    # readGInt4: ... - 0x4081020, signed.
    ("read_gint4", [0, 0, 0, 0], -0x4081020),
    # readGInt5: unsigned 32-bit sum, so lanes past 127 carry.
    ("read_gint5", [0, 0, 0, 0, 0], (1 << 32) - 0x4081020),
    ("read_gint5", [32, 32, 32, 255, 255], (223 << 7) + 223),
])
def test_out_of_range_reads_match_the_reference(method, data, expected):
    assert read(method, data) == expected


def test_gstring_lengths_wrap_then_clamp_and_keep_the_text():
    # `>> (char)text.length() << text`: the whole text follows a clamped byte.
    for length, prefix in ((223, 255), (224, 255), (255, 255), (256, 32), (300, 76)):
        data = PacketBuilder().write_gstring("x" * length).build()
        assert data[0] == prefix and data[1:] == b"x" * length
    data = PacketBuilder().write_gstring_short("x" * 28768).build()
    assert data[:2] == b"\xff\xff" and len(data) == 2 + 28768


def test_gstring_short_reads_an_unsigned_length():
    reader = PacketReader(b"\x00\x00abc")
    assert reader.read_gstring_short() == "abc"   # 61408 bytes asked, 3 there


@pytest.mark.parametrize(("value", "expected"), [
    (0, 0), (127, 127), (128, -128), (255, -1), (-129, 127), (-192, 64)])
def test_int8(value, expected):
    assert int8(value) == expected
