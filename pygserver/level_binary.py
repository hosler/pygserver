"""
pygserver.level_binary - the binary level file formats.

Reads the packed formats the reference loader accepts: GR-V1.00..GR-V1.05 and
Z3-V1.02..Z3-V1.04 (GServer-v2 LevelLoader.cpp :431-485 (the GR-format loader), :405-429 (the
Z3-format loader), binary readers :487-758; read from origin/beta4 at 4182ea83, which
carries the readPackedIntegral fix 793ce6c5).

The reference reads through a std::ifstream wrapper (File.cpp). This module
reproduces that stream's observable behaviour, because the loader leans on it:
a read that runs past the end sets the end-of-file flag and yields zeros, the
flag is only set by such a read (so the last byte is not "finished" until one
more read is attempted), every later read returns a default without touching
the data, and getline sets the flag when the final line has no newline
(File.cpp:196-345, 494-499). All reads are bounded by the data in hand, so a
truncated or hostile file ends the loop instead of allocating.

Strings here are latin-1 text, like the text level parser.
"""

import re
from typing import Dict, List

# Layer index 0 holds the base board; layers above it are 0xFFFF where empty
# (LevelLoader.cpp:543, 568-571, 591-592), as in the GLEVNW01 reader.
_EMPTY_LAYER_TILE = 0xFFFF
_MAX_TILE_COUNT = 64 * 64
_MAX_BADDIES = 50          # attachStaticDataToLevel keeps the first 50 (:318)

_GR_VERSIONS = {
    b"GR-V1.00": 0, b"GR-V1.01": 1, b"GR-V1.02": 2,
    b"GR-V1.03": 3, b"GR-V1.04": 4, b"GR-V1.05": 5,
}
_ZELDA_VERSIONS = {b"Z3-V1.02": 2, b"Z3-V1.03": 3, b"Z3-V1.04": 4}

# Sign text alphabet and escape tables (LevelSign.cpp:21-26, decodeSignCode
# :75-113). Index = wire byte minus 32.
_SIGN_CHARACTERS = ("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
                    "0123456789!?-.,#>()#####\"####':/~&### <####;\n")
_SIGN_SYMBOLS = "ABXYudlrhxyz#4."
_CTAB_INDEX = (0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 15, 17)
_CTAB = (91, 92, 93, 94, 77, 78, 79, 80, 74, 75, 71, 72, 73, 86, 86, 87, 88, 67)


class _Stream:
    """Byte stream with std::ifstream end-of-file semantics (File.cpp)."""

    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos
        self.eof = False

    def finished(self) -> bool:
        return self.eof

    def byte(self) -> int:
        """readIntegral<1> (File.h:353-363)."""
        if self.eof:
            return 0
        if self.pos >= len(self.data):
            self.eof = True
            return 0
        value = self.data[self.pos]
        self.pos += 1
        return value

    def packed_byte(self) -> int:
        """readPackedIntegral<1> (File.h:301-337): one byte minus 32, as uint8."""
        if self.eof:
            return 0
        return (self.byte() - 32) & 0xFF

    def line(self) -> bytes:
        """readLine (File.cpp:309-323): up to LF, one trailing CR removed."""
        if self.eof:
            return b""
        if self.pos >= len(self.data):
            self.eof = True
            return b""
        end = self.data.find(b"\n", self.pos)
        if end < 0:
            result = self.data[self.pos:]
            self.pos = len(self.data)
            self.eof = True
        else:
            result = self.data[self.pos:end]
            self.pos = end + 1
        if result.endswith(b"\r"):
            result = result[:-1]
        return result

    def lines_until(self, end_key: bytes):
        """readLinesUntilSectionEnd (File.cpp:408-417)."""
        while not self.eof:
            result = self.line()
            if result.strip() == end_key:
                break
            yield result


def _signed(value: int) -> int:
    """A byte as C++ int8_t / signed char."""
    return value - 256 if value > 127 else value


def _to_number(token: bytes, low: int, high: int) -> int:
    """string::toNumber<T>: std::from_chars base 10, whole token, else 0
    (StringUtils.h:1320-1346). Out of range or trailing text yields 0."""
    text = token.decode("latin-1")
    negative = low < 0 and text.startswith("-")
    body = text[1:] if negative else text
    if not (body.isascii() and body.isdigit()):
        return 0
    value = int(text)
    return value if low <= value <= high else 0


def _split_whitespace(line: bytes) -> List[bytes]:
    """splitToVectorView(line, " ") family: empty tokens dropped. The
    reference binary link reader splits on a space only (:610); tabs stay."""
    return [part for part in line.split(b" ") if part]


def _read_tiles(stream: _Stream, bits: int, layers: int, level) -> None:
    """loadBinaryTiles (LevelLoader.cpp:487-600)."""
    mask = (0x7FF, 0xFFF, 0x1FFF)[bits - 11]
    rle_flag = (0x400, 0x800, 0x1000)[bits - 11]
    for layer in range(layers):
        if stream.finished():
            break
        extra = layer != 0
        if extra:
            board = level.board_layers.setdefault(
                layer, bytearray(b"\xff\xff" * _MAX_TILE_COUNT))
        else:
            board = level._tiles

        def put(index: int, tile: int) -> None:
            board[index * 2:index * 2 + 2] = (tile & 0xFFFF).to_bytes(2, "little")

        buffer = 0
        read = 0
        count = 1
        index = 0
        double_mode = False
        pair = [-1, -1]
        while index < _MAX_TILE_COUNT and not stream.finished():
            while read < bits:
                buffer += stream.byte() << read
                read += 8
            code = buffer & mask
            buffer >>= bits
            read -= bits

            if code & rle_flag:
                if code & 0x100:
                    double_mode = True
                count = code & 0xFF
                continue

            if count == 1:
                if extra and code == 0xFFF:
                    code = _EMPTY_LAYER_TILE
                put(index, code)
                index += 1
                continue

            if double_mode:
                if pair[0] == -1:
                    pair[0] = code
                    continue
                pair[1] = code
                first = _EMPTY_LAYER_TILE
                second = pair[1]
                if not extra or pair[0] != 0xFFF:
                    first = pair[0]
                if extra and pair[1] == 0xFFF:
                    second = _EMPTY_LAYER_TILE
                for _ in range(count):
                    if index >= _MAX_TILE_COUNT - 1:
                        break
                    put(index, first)
                    put(index + 1, second)
                    index += 2
                pair = [-1, -1]
                double_mode = False
                count = 1
            else:
                for _ in range(count):
                    if index >= _MAX_TILE_COUNT:
                        break
                    tile = _EMPTY_LAYER_TILE if extra and code == 0xFFF else code
                    put(index, tile)
                    index += 1
                count = 1


def _read_links(stream: _Stream, level) -> None:
    """loadBinaryLinks (:602-635). A link to a missing level file (:629-630)
    is dropped afterwards, for both readers, by Level.drop_missing_links."""
    while not stream.finished():
        line = stream.line()
        if not line or line == b"#":
            break
        parts = _split_whitespace(line)
        if len(parts) < 7:
            continue
        end = len(parts)
        level._links.append({
            "dest_level": b" ".join(parts[:end - 6]).decode("latin-1"),
            "x": _to_number(parts[end - 6], 0, 255),
            "y": _to_number(parts[end - 5], 0, 255),
            "width": _to_number(parts[end - 4], 0, 255),
            "height": _to_number(parts[end - 3], 0, 255),
            "dest_x": parts[end - 2].decode("latin-1"),
            "dest_y": parts[end - 1].decode("latin-1"),
        })


def _read_baddies(stream: _Stream, level, with_verses: bool) -> None:
    """loadBinaryBaddies (:637-666): int8 x, y, type; FF FF FF ends the list."""
    baddies: List[Dict] = []
    while not stream.finished():
        x = _signed(stream.byte())
        y = _signed(stream.byte())
        kind = _signed(stream.byte())
        if x == -1 and y == -1 and kind == -1:
            stream.line()
            break
        verses: List[str] = []
        if with_verses:
            parts = [p for p in stream.line().split(b"\\") if p]
            verses = [p.decode("latin-1") for p in parts[:3]]
        baddies.append({"x": float(x), "y": float(y), "type": kind, "verses": verses})
    level._baddies.extend(baddies[:_MAX_BADDIES])


def _read_npcs(stream: _Stream, level) -> None:
    """loadBinaryNPCs (:668-692): GCHAR x, y, then image#code with 0xA7 as LF."""
    while not stream.finished():
        line = stream.line()
        if not line or line == b"#" or len(line) < 2:
            break
        x = float(_signed(line[0]) - 32)
        y = float(_signed(line[1]) - 32)
        rest = line[2:]
        cut = rest.find(b"#")
        if cut < 0:
            image, code = rest, b""
        else:
            image, code = rest[:cut], rest[cut + 1:]
        level._npc_defs.append({
            "x": x, "y": y,
            "image": image.decode("latin-1"),
            "code": code.replace(b"\xa7", b"\n").decode("latin-1"),
        })


def _read_chests(stream: _Stream, level) -> None:
    """loadBinaryChests (:694-709): GCHAR x, y, item, sign index."""
    while not stream.finished():
        line = stream.line()
        if not line or line == b"#" or len(line) < 4:
            break
        level._chests.append({
            "x": (line[0] - 32) & 0xFF,
            "y": (line[1] - 32) & 0xFF,
            "item": _signed((line[2] - 32) & 0xFF),
            "sign": _signed((line[3] - 32) & 0xFF),
        })


def decode_sign_text(encoded: bytes) -> str:
    """LevelSign::decodeSignCode (LevelSign.cpp:75-113). Bytes outside the
    alphabet produce nothing (the reference indexes past the table)."""
    out: List[str] = []
    for raw in encoded:
        letter = (raw - 32) & 0xFF
        code_id = -1
        for j in range(16):
            if _CTAB[j] == letter:
                code_id = j
                break
        if code_id >= 0:
            for j in range(14):
                if _CTAB_INDEX[j] == code_id:
                    out.append("#" + _SIGN_SYMBOLS[j])
                    break
        elif letter < len(_SIGN_CHARACTERS):
            out.append(_SIGN_CHARACTERS[letter])
    text = "".join(out)
    lowered = text.lower()
    while "#k(13)" in lowered:
        at = lowered.index("#k(13)")
        text = text[:at] + text[at + 6:]
        lowered = text.lower()
    return text


def _read_signs(stream: _Stream, level) -> None:
    """loadBinarySigns (:711-725): GCHAR x, y, encoded text; empty line ends."""
    while not stream.finished():
        line = stream.line()
        if not line or len(line) < 2:
            break
        key = ((line[0] - 32) & 0xFF, (line[1] - 32) & 0xFF)
        level._signs[key] = decode_sign_text(line[2:])


# strtod's decimal and inf/nan forms, matched as a prefix (StringUtils.h:1382-1409:
# whatever strtod reads from the trimmed token, 0.0 when it reads nothing).
_HEIGHT_NUMBER = re.compile(
    rb"[+-]?(?:inf(?:inity)?|nan|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)",
    re.IGNORECASE)
HEIGHT_COUNT = 81          # a 9x9 grid (LevelLoader.cpp:751, :937)


def height_value(token: bytes) -> float:
    """string::toDouble(string::trim(token)) as the height readers use it."""
    match = _HEIGHT_NUMBER.match(token.strip())
    if match is None:
        return 0.0
    try:
        return float(match.group(0))
    except ValueError:
        return 0.0


def height_values(rows) -> List[float]:
    """The HEIGHTS rows as the reference keeps them (LevelLoader.cpp:743-756,
    :930-942): every non-empty comma-separated token of every row, and the
    whole list dropped unless it holds exactly 81 values."""
    values = [height_value(token) for row in rows
              for token in row.split(b",") if token]
    return values if len(values) == HEIGHT_COUNT else []


def _read_heights(stream: _Stream, level) -> None:
    """loadBinaryHeights (:727-758): optional HEIGHTS block of 81 values."""
    if stream.finished():
        return
    start = stream.pos
    if stream.line() != b"HEIGHTS":
        stream.pos = start
        return
    level.heights = height_values(stream.lines_until(b"HEIGHTSEND"))


def is_binary_magic(magic: bytes) -> bool:
    return magic[:3] in (b"GR-", b"Z3-")


def parse_binary_level(level, data: bytes) -> bool:
    """Fill `level` from a GR-/Z3- file. `data` includes the 8-byte magic.
    Returns False for a magic the reference accepts as a prefix but refuses as
    a version (the loaders at :405-447 return false, leaving the level blank)."""
    magic = data[:8]
    stream = _Stream(data, 8)
    if magic in _GR_VERSIONS:
        version = _GR_VERSIONS[magic]
        layers = 1
        if version >= 5:
            layers = stream.packed_byte()
        _read_tiles(stream, 13 if version > 1 else 12, layers, level)
        _read_links(stream, level)
        _read_baddies(stream, level, True)
        _read_npcs(stream, level)
        if version > 0:
            _read_chests(stream, level)
        _read_signs(stream, level)
        if version > 4:
            _read_heights(stream, level)
        return True
    if magic in _ZELDA_VERSIONS:
        version = _ZELDA_VERSIONS[magic]
        _read_tiles(stream, 11 if version == 2 else 12, 1, level)
        _read_links(stream, level)
        _read_baddies(stream, level, version > 3)
        _read_signs(stream, level)
        return True
    return False
