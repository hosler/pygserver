"""Binary level files (GR-V1.xx / Z3-V1.xx), per GServer-v2 LevelLoader.cpp."""

import asyncio
import os
import random
from types import SimpleNamespace
from pathlib import Path

import pytest

from pygserver.level import Level, LevelLoadError
from pygserver.level_binary import decode_sign_text
from pygserver.world import World

WORKSPACE = Path(__file__).resolve().parents[2]


# -- a small encoder (the writer side of the formats) -------------------------

def pack_codes(codes, bits):
    """Codes into a little-endian bit stream, LSB first."""
    buffer, held, out = 0, 0, bytearray()
    for code in codes:
        buffer |= code << held
        held += bits
        while held >= 8:
            out.append(buffer & 0xFF)
            buffer >>= 8
            held -= 8
    if held:
        out.append(buffer & 0xFF)
    return bytes(out)


def rle_codes(tiles, bits, layer=0):
    """Plain single tiles; runs use the control code 'flag | count'."""
    flag = 1 << (bits - 1)
    codes, i = [], 0
    while i < len(tiles):
        run = 1
        while i + run < len(tiles) and tiles[i + run] == tiles[i] and run < 64:
            run += 1
        tile = tiles[i] & ((1 << bits) - 1)
        if layer and tiles[i] == 0xFFFF:
            tile = 0xFFF
        if run > 2:
            codes += [flag | run, tile]
        else:
            codes += [tile] * run
        i += run
    return codes


def gchar(value):
    return bytes([value + 32])


def sign_wire(text):
    table = ("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
             "0123456789!?-.,#>()#####\"####':/~&### <####;\n")
    return bytes(table.index(c) + 32 for c in text)


def build(magic, tiles, *, bits, layers=None, links=(), baddies=(), npcs=(),
          chests=(), signs=(), heights=None, verses=True, with_npcs=True,
          with_chests=True):
    data = bytearray(magic)
    boards = [tiles] if layers is None else layers
    if layers is not None:
        data += gchar(len(layers))
    for n, board in enumerate(boards):
        data += pack_codes(rle_codes(board, bits, n), bits)
    for link in links:
        data += link.encode() + b"\n"
    data += b"#\n" if links else b"\n"
    for x, y, kind, verse in baddies:
        data += bytes([x & 0xFF, y & 0xFF, kind & 0xFF])
        if verses:
            data += verse.encode() + b"\n"
    data += b"\xff\xff\xff\n"
    if with_npcs:
        for x, y, image, code in npcs:
            data += gchar(x) + gchar(y) + image.encode() + b"#"
            data += code.replace("\n", "\xa7").encode("latin-1") + b"\n"
        data += b"#\n"
    if with_chests:
        for x, y, item, sign in chests:
            data += gchar(x) + gchar(y) + gchar(item) + gchar(sign) + b"\n"
        data += b"#\n"
    for x, y, text in signs:
        data += gchar(x) + gchar(y) + sign_wire(text) + b"\n"
    if heights is not None:
        data += b"\nHEIGHTS\n"
        for row in range(9):
            data += ",".join(str(h) for h in heights[row * 9:row * 9 + 9]).encode() + b"\n"
        data += b"HEIGHTSEND\n"
    return bytes(data)


def board(fn):
    return [fn(i) for i in range(4096)]


def tiles_of(level):
    return [level._tiles[i] | (level._tiles[i + 1] << 8) for i in range(0, 8192, 2)]


def load(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return Level.load(str(path))


FULL = dict(
    links=["other.nw 1 2 3 4 5.5 playery+1", "my level.nw 0 0 2 2 10 10"],
    baddies=[(10, 20, 2, "hi\\ouch\\attack"), (5, 6, 0, "")],
    npcs=[(4, 5, "door.png", "if (playerenters) {\nsay2 hi;\n}")],
    chests=[(7, 8, 3, 2)],
    signs=[(9, 10, "Hello\nWorld")],
)


def check_sections(level):
    assert level._links[0] == {
        "dest_level": "other.nw", "x": 1, "y": 2, "width": 3, "height": 4,
        "dest_x": "5.5", "dest_y": "playery+1"}
    assert level._links[1]["dest_level"] == "my level.nw"
    assert level._baddies == [
        {"x": 10.0, "y": 20.0, "type": 2, "verses": ["hi", "ouch", "attack"]},
        {"x": 5.0, "y": 6.0, "type": 0, "verses": []}]
    assert level._npc_defs == [{
        "x": 4.0, "y": 5.0, "image": "door.png",
        "code": "if (playerenters) {\nsay2 hi;\n}"}]
    assert level._chests == [{"x": 7, "y": 8, "item": 3, "sign": 2}]
    assert level._signs == {(9, 10): "Hello\nWorld"}


# -- formats ------------------------------------------------------------------

@pytest.mark.parametrize("magic,bits", [
    (b"GR-V1.01", 12), (b"GR-V1.02", 13), (b"GR-V1.03", 13), (b"GR-V1.04", 13)])
def test_gr_versions_load_all_sections(tmp_path, magic, bits):
    mask = (1 << (bits - 1)) - 1
    tiles = board(lambda i: (i * 7) % mask if i % 100 > 10 else 5)
    level = load(tmp_path, "a.zelda", build(magic, tiles, bits=bits, **FULL))
    assert tiles_of(level) == tiles
    assert level._base_tiles == level._tiles
    check_sections(level)


def test_gr_v100_has_no_chest_section(tmp_path):
    kw = dict(FULL, chests=[])
    data = build(b"GR-V1.00", board(lambda i: i % 300), bits=12,
                 with_chests=False, **kw)
    level = load(tmp_path, "a.graal", data)
    assert tiles_of(level) == board(lambda i: i % 300)
    assert level._chests == [] and level._signs == {(9, 10): "Hello\nWorld"}


def test_v105_layers_and_empty_marker(tmp_path):
    base = board(lambda i: 100 + i % 50)
    layer1 = board(lambda i: 0xFFFF if i % 3 else 17)
    data = build(b"GR-V1.05", None, bits=13, layers=[base, layer1],
                 heights=list(range(81)), **FULL)
    level = load(tmp_path, "a.graal", data)
    assert tiles_of(level) == base
    got = [int.from_bytes(level.board_layers[1][i:i + 2], "little")
           for i in range(0, 8192, 2)]
    assert got == layer1
    check_sections(level)
    assert level._unsupported_features == []
    assert level.heights == [float(h) for h in range(81)]


def test_v105_bad_height_count_is_dropped(tmp_path):
    data = build(b"GR-V1.05", None, bits=13, layers=[board(lambda i: 1)],
                 heights=list(range(81)))
    data = data.replace(b"HEIGHTSEND", b"8,8\nHEIGHTSEND")
    level = load(tmp_path, "a.zelda", data)
    assert level._unsupported_features == [] and level.heights == []


def test_v104_reads_no_heights(tmp_path):
    """The reference reads HEIGHTS only for GR-V1.05 (:479)."""
    data = build(b"GR-V1.04", board(lambda i: 1), bits=13, heights=list(range(81)))
    level = load(tmp_path, "a.zelda", data)
    assert level._unsupported_features == [] and level.heights == []


def test_height_values_follow_strtod(tmp_path):
    """string::toDouble(trim(v)) (StringUtils.h:1382-1409): a number prefix
    is read, a token with none is 0.0, empty tokens are skipped."""
    heights = ["1.5", " -2 ", "3e2", "4abc", "x", ".5"] + ["0"] * 75
    data = build(b"GR-V1.05", None, bits=13, layers=[board(lambda i: 1)],
                 heights=heights)
    data = data.replace(b"HEIGHTS\n1.5,", b"HEIGHTS\n1.5,,")
    level = load(tmp_path, "a.zelda", data)
    assert level.heights[:6] == [1.5, -2.0, 300.0, 4.0, 0.0, 0.5]
    assert len(level.heights) == 81


def test_v105_heights_round_trip_through_save(tmp_path):
    """Heights are kept, so the level serializes (it used to refuse) and the
    saved GLEVNW01 text reads back the same heights and sections."""
    heights = [h / 4 - 3 for h in range(81)]
    data = build(b"GR-V1.05", None, bits=13,
                 layers=[board(lambda i: 100 + i % 50)], heights=heights, **FULL)
    level = load(tmp_path, "a.zelda", data)
    assert level.heights == heights
    saved = tmp_path / "saved.nw"
    level.save_to_file(saved)
    again = Level.load(str(saved))
    assert again.heights == heights
    assert again._tiles == level._tiles
    assert again._links == level._links and again._signs == level._signs
    assert again._chests == level._chests and again._npc_defs == level._npc_defs
    assert again.serialize() == level.serialize()


def test_text_level_heights_round_trip(tmp_path):
    """GLEVNW01 HEIGHTS (LevelLoader.cpp:928-943) is read, kept and written
    back; a wrong count is dropped like the binary section."""
    rows = "\n".join(",".join(str(r * 9 + c) for c in range(9)) for r in range(9))
    path = tmp_path / "h.nw"
    path.write_text(f"GLEVNW01\nHEIGHTS\n{rows}\nHEIGHTSEND\n", encoding="latin-1")
    level = Level.load(str(path))
    assert level.heights == [float(v) for v in range(81)]
    assert level._unsupported_features == []
    assert "HEIGHTS" in level.serialize()
    path.write_text("GLEVNW01\nHEIGHTS\n1,2,3\nHEIGHTSEND\n", encoding="latin-1")
    short = Level.load(str(path))
    assert short.heights == [] and "HEIGHTS" not in short.serialize()


def test_z3_v102_uses_11_bit_codes(tmp_path):
    tiles = board(lambda i: (i * 3) % 1000)
    data = build(b"Z3-V1.02", tiles, bits=11, baddies=[(1, 2, 3, "")],
                 verses=False, with_npcs=False, with_chests=False,
                 signs=[(1, 1, "x")])
    level = load(tmp_path, "a.zelda", data)
    assert tiles_of(level) == tiles
    assert level._baddies[0]["verses"] == [] and level._signs == {(1, 1): "x"}


def test_z3_v104_has_baddy_verses_and_no_npcs(tmp_path):
    data = build(b"Z3-V1.04", board(lambda i: 9), bits=12,
                 baddies=[(3, 4, 1, "a\\b")], with_npcs=False,
                 with_chests=False, links=["x.nw 0 0 1 1 1 1"])
    level = load(tmp_path, "a.zelda", data)
    assert level._baddies[0]["verses"] == ["a", "b"]
    assert level._links[0]["dest_level"] == "x.nw"
    assert level._npc_defs == [] and level._chests == []


def test_double_run(tmp_path):
    flag = 0x1000
    codes = [flag | 0x100 | 4, 5, 6] + [7] * 4088
    stream = b"GR-V1.02" + pack_codes(codes, 13) + b"\n#\n\xff\xff\xff\n#\n#\n"
    level = load(tmp_path, "a.graal", stream)
    got = tiles_of(level)
    assert got[:8] == [5, 6] * 4 and got[8] == 7 and got[-1] == 7


def test_dispatch_on_magic_not_suffix(tmp_path):
    tiles = board(lambda i: 3)
    gr_level = build(b"GR-V1.03", tiles, bits=13)
    for name in ("x.nw", "x.zelda", "x.graal"):
        assert tiles_of(load(tmp_path, name, gr_level)) == tiles
    text = b"GLEVNW01\nBOARD 0 0 2 0 AAAB\n"
    assert tiles_of(load(tmp_path, "y.graal", text))[:2] == [0, 1]


def test_unknown_magic_loads_blank(tmp_path):
    level = load(tmp_path, "a.graal", b"GR-V9.99" + b"\x01" * 50)
    assert tiles_of(level) == [0] * 4096


def test_short_file_raises_load_error(tmp_path):
    with pytest.raises(LevelLoadError):
        load(tmp_path, "a.graal", b"GR-V1")


def test_link_numbers_follow_from_chars(tmp_path):
    """Decimal or out-of-range link numbers read as 0 (toNumber<uint8_t>)."""
    data = build(b"GR-V1.03", board(lambda i: 1), bits=13,
                 links=["a.nw 31.0 300 2 3 1 1"])
    link = load(tmp_path, "a.graal", data)._links[0]
    assert (link["x"], link["y"], link["width"], link["height"]) == (0, 0, 2, 3)


def test_baddy_cap_and_signed_coordinates(tmp_path):
    data = build(b"GR-V1.03", board(lambda i: 1), bits=13,
                 baddies=[(250, 3, 1, "")] + [(1, 1, 1, "")] * 80)
    level = load(tmp_path, "a.graal", data)
    assert len(level._baddies) == 50
    assert level._baddies[0]["x"] == -6.0


def test_sign_escapes_decode():
    assert decode_sign_text(bytes([91 + 32])) == "#A"
    assert decode_sign_text(sign_wire("Hi there")) == "Hi there"
    # "#K(13)" is the line-break marker and is removed (LevelSign.cpp:111).
    assert decode_sign_text(sign_wire("a#K(13)b")) == "ab"


# -- hostile input ------------------------------------------------------------

@pytest.mark.parametrize("magic", [b"GR-V1.05", b"GR-V1.03", b"Z3-V1.02", b"Z3-V1.04"])
def test_truncation_and_noise_never_escape(tmp_path, magic):
    good = build(magic, board(lambda i: (i * 11) % 2000), bits=13,
                 layers=[board(lambda i: i % 9)] * 2 if magic == b"GR-V1.05" else None,
                 **FULL)
    rng = random.Random(5)
    cases = [good[:n] for n in range(8, len(good), max(1, len(good) // 60))]
    cases += [magic + bytes(rng.randrange(256) for _ in range(rng.randrange(0, 3000)))
              for _ in range(25)]
    cases += [magic + b"\xff" * 5000, magic + b"\x00" * 5000, magic + b"\x1f" * 3000]
    for data in cases:
        level = load(tmp_path, "h.graal", data)
        assert len(level._tiles) == 8192 and len(level._baddies) <= 50


def test_many_layers_stay_bounded(tmp_path):
    level = load(tmp_path, "h.graal", b"GR-V1.05" + b"\xff" + b"\x55" * 400)
    assert len(level.board_layers) <= 255


# -- real files, found by content (read in place, skipped when absent) -----------

MAGICS = (b"GR-V1.00", b"GR-V1.01", b"GR-V1.02", b"GR-V1.03", b"GR-V1.04",
          b"GR-V1.05", b"Z3-V1.02", b"Z3-V1.03", b"Z3-V1.04")
SAMPLE_ROOTS = (WORKSPACE / "Preagonal/server-configs", WORKSPACE / "third-party")
MAX_DEPTH, MAX_FILES, MAX_SIZE = 8, 30000, 1 << 20


def discover_samples():
    """Files whose first 8 bytes are a binary level magic. The walk is bounded
    in depth and file count and skips .git, so collection stays fast."""
    found, seen = [], 0
    for root in SAMPLE_ROOTS:
        if not root.is_dir():
            continue
        base_depth = len(root.parts)
        for here, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d != ".git")
            if len(Path(here).parts) - base_depth >= MAX_DEPTH:
                dirs[:] = []
            for name in sorted(files):
                seen += 1
                if seen > MAX_FILES:
                    return found
                path = os.path.join(here, name)
                try:
                    if os.path.getsize(path) > MAX_SIZE:
                        continue
                    with open(path, "rb") as handle:
                        if handle.read(8) in MAGICS:
                            found.append(path)
                except OSError:
                    continue
    return found


REAL = discover_samples()


def sample_id(path):
    return os.path.relpath(path, WORKSPACE)


@pytest.mark.skipif(not REAL, reason="sample level checkouts absent")
@pytest.mark.parametrize("path", REAL, ids=[sample_id(p) for p in REAL])
def test_real_binary_levels_load(path):
    level = Level.load(path)
    assert any(level._tiles)
    assert level.mod_time > 0
    assert max(tiles_of(level)) < 8192


def one_sample_per_magic():
    chosen = {}
    for path in REAL:
        with open(path, "rb") as handle:
            chosen.setdefault(handle.read(8), path)
    return [chosen[m] for m in sorted(chosen)]


def reload_in_place(path):
    """Run World.reload_level on a blank cached level that points at `path`."""
    cached = Level(os.path.basename(path))
    cached.file_path = str(path)
    manager = World.__new__(World)
    manager.server = SimpleNamespace(
        npc_manager=None, item_manager=None, baddy_manager=None,
        _register_level_features=lambda level: asyncio.sleep(0))
    manager.get_level = lambda name: cached  # the lookup reload_level uses
    asyncio.run(manager.reload_level(cached.name))
    return cached


def assert_reload_equals_fresh(path):
    fresh = Level.load(str(path))
    cached = reload_in_place(path)
    assert any(fresh._tiles)
    assert cached._tiles == fresh._tiles
    assert cached.board_layers == fresh.board_layers
    assert cached._links == fresh._links and cached._signs == fresh._signs
    assert cached._baddies == fresh._baddies and cached._chests == fresh._chests
    assert cached._npc_defs == fresh._npc_defs
    assert cached.heights == fresh.heights


def test_reload_matches_fresh_load_synthetic(tmp_path):
    base = board(lambda i: 100 + i % 50)
    layer1 = board(lambda i: 0xFFFF if i % 3 else 17)
    path = tmp_path / "r.zelda"
    path.write_bytes(build(b"GR-V1.05", None, bits=13, layers=[base, layer1],
                           heights=list(range(81)), **FULL))
    assert_reload_equals_fresh(path)


@pytest.mark.skipif(not REAL, reason="sample level checkouts absent")
@pytest.mark.parametrize("path", one_sample_per_magic(),
                         ids=[sample_id(p) for p in one_sample_per_magic()])
def test_reload_matches_fresh_load_real(path):
    assert_reload_equals_fresh(path)


@pytest.mark.skipif(not all(r.is_dir() for r in SAMPLE_ROOTS),
                    reason="sample level checkouts absent")
def test_discovery_finds_the_known_samples():
    assert len(REAL) >= 10
