"""``python -m pygserver.world3d.tools``: gen-assets, heightmap-from-image, validate, convert-world,
with hostile inputs."""
import json
import struct
import zlib
from pathlib import Path

import pytest

pytest.importorskip("reborn_protocol.link3d")

from pygserver.world3d import assets_gen, tools  # noqa: E402
from pygserver.world3d.config3d import parse_world3d  # noqa: E402

from .test_world3d_assets import assets  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def run(*argv):
    return tools.main([str(a) for a in argv])


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def png(width, height, color_type=0, depth=8, interlace=0, rows=None, raw=None):
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    if raw is None:
        raw = b"".join(b"\x00" + (rows[y] if rows else bytes(width * channels)) for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, color_type, 0, 0,
                                                               interlace))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


@pytest.fixture(autouse=True)
def cached_assets(monkeypatch):
    monkeypatch.setattr(assets_gen, "build_assets", lambda seed=1: assets(seed))


# -- gen-assets -----------------------------------------------------------------------------------


def test_gen_assets_writes_the_set_and_nothing_else(tmp_path, capsys):
    out = tmp_path / "content"
    assert run("gen-assets", out) == 0
    assert sorted(p.name for p in out.iterdir()) == sorted(assets())
    assert [p.name for p in tmp_path.iterdir()] == ["content"]
    assert "wrote %d files" % len(assets()) in capsys.readouterr().out


def test_gen_assets_refuses_a_file_or_a_link_as_the_folder(tmp_path, capsys):
    f = tmp_path / "f"
    f.write_text("x")
    assert run("gen-assets", f) == 1
    link = tmp_path / "ln"
    link.symlink_to(tmp_path)
    assert run("gen-assets", link) == 1
    assert "error:" in capsys.readouterr().err
    assert f.read_text() == "x" and not (tmp_path / "grass.png").exists()


# -- heightmap-from-image --------------------------------------------------------------------------


def test_a_greyscale_gradient_becomes_a_heightmap(tmp_path):
    rows = [bytes([x * 255 // 3 for x in range(4)]) for _ in range(4)]
    img = tmp_path / "h.png"
    img.write_bytes(png(4, 4, 0, rows=rows))
    out = tmp_path / "hm.json"
    assert run("heightmap-from-image", img, "--out", out, "--low", 0, "--high", 51) == 0
    grid = json.loads(out.read_text())["heightmap"]
    assert len(grid) == 256 and all(len(r) == 256 for r in grid)
    assert grid[0][0] == 0.0 and grid[100][255] == 51.0
    assert grid[7][128] == pytest.approx(25.5, abs=0.2) and all(grid[j][i] <= grid[j][i + 1]
                                                                  for j in (0, 9) for i in range(255))
    assert all(h * 8 == int(h * 8) for h in grid[3])               # the wire's eighth of a metre


def test_rgb_png_with_every_row_filter_reads_back(tmp_path):
    w, h = 6, 5
    plain = [bytes((x * 40 + y * 3 + c * 7) % 256 for x in range(w) for c in range(3)) for y in range(h)]
    raw = bytearray()
    prev = bytes(w * 3)
    for y, row in enumerate(plain):
        ftype = y % 5
        out = bytearray()
        for i, v in enumerate(row):
            a = row[i - 3] if i >= 3 else 0
            b = prev[i]
            c = prev[i - 3] if i >= 3 else 0
            pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
            pred = (0, a, b, (a + b) >> 1, a if pa <= pb and pa <= pc else (b if pb <= pc else c))[ftype]
            out.append((v - pred) & 255)
        raw += bytes([ftype]) + out
        prev = row
    width, height, ch, pix = tools.read_png(png(w, h, 2, raw=bytes(raw)))
    assert (width, height, ch) == (w, h, 3) and pix == b"".join(plain)


def test_merge_replaces_the_generator_in_a_world(tmp_path):
    world = json.loads((ROOT / "config" / "world3d.json").read_text())
    src = tmp_path / "w.json"
    src.write_text(json.dumps(world))
    img = tmp_path / "h.png"
    img.write_bytes(png(2, 2, 0, rows=[b"\x00\xff", b"\xff\x00"]))
    out = tmp_path / "merged.json"
    assert run("heightmap-from-image", img, "--out", out, "--merge", src, "--high", 30) == 0
    merged = json.loads(out.read_text())
    assert "generator" not in merged["terrain"] and len(merged["terrain"]["heightmap"]) == 256
    parse_world3d(out.read_text())
    bare = tmp_path / "bare.json"
    bare.write_text('{"spawn": [0,0,1]}')
    assert run("heightmap-from-image", img, "--out", tmp_path / "x.json", "--merge", bare) == 1


@pytest.mark.parametrize("data, message", [
    (b"GIF89a....", "not a PNG"),
    (b"", "not a PNG"),
    (png(40000, 40000), "limit"),
    (png(4096, 4096), "limit"),
    (png(4, 4, 3), "colour type 3"),
    (png(4, 4, 6), "colour type 6"),
    (png(4, 4, 4), "colour type 4"),
    (png(4, 4, 0, depth=16), "bit depth 16"),
    (png(4, 4, 0, interlace=1), "interlaced"),
    (png(0, 4), "limit"),
])
def test_hostile_or_unsupported_pngs_get_a_clear_error(tmp_path, capsys, data, message):
    img = tmp_path / "bad.png"
    img.write_bytes(data)
    out = tmp_path / "o.json"
    assert run("heightmap-from-image", img, "--out", out) == 1
    assert message in capsys.readouterr().err and not out.exists()


def test_a_png_with_a_bad_checksum_or_a_decompression_bomb_or_cut_data_is_refused(tmp_path, capsys):
    good = png(8, 8, 0)
    broken = bytearray(good)
    broken[20] ^= 0xFF                                    # inside IHDR
    bomb = png(8, 8, 0, raw=b"\x00" * (8 * 9 * 1000))     # inflates to far more than the header says
    short = png(8, 8, 0, raw=b"\x00" * 10)
    truncated = good[:40]
    for name, data in (("crc", bytes(broken)), ("bomb", bomb), ("short", short), ("cut", truncated)):
        f = tmp_path / (name + ".png")
        f.write_bytes(data)
        assert run("heightmap-from-image", f, "--out", tmp_path / (name + ".json")) == 1, name
        assert not (tmp_path / (name + ".json")).exists()
    assert capsys.readouterr().err.count("error:") == 4


def test_an_image_over_the_size_cap_is_not_read(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tools, "MAX_IMAGE_FILE_BYTES", 100)
    img = tmp_path / "big.png"
    img.write_bytes(png(64, 64, 0, rows=[bytes(range(64))] * 64))
    assert run("heightmap-from-image", img, "--out", tmp_path / "o.json") == 1
    assert "larger than" in capsys.readouterr().err


def test_outputs_never_go_through_a_link_or_into_a_folder(tmp_path, capsys):
    img = tmp_path / "h.png"
    img.write_bytes(png(2, 2, 0))
    target = tmp_path / "victim"
    target.write_text("keep")
    link = tmp_path / "ln.json"
    link.symlink_to(target)
    assert run("heightmap-from-image", img, "--out", link) == 1
    assert run("heightmap-from-image", img, "--out", tmp_path) == 1
    assert run("heightmap-from-image", img, "--out", tmp_path / "nodir" / "o.json") == 1
    assert target.read_text() == "keep"
    assert run("heightmap-from-image", img, "--out", tmp_path / "o.json", "--high", "nan") == 1


def test_an_image_that_is_a_link_or_a_folder_is_refused(tmp_path):
    real = tmp_path / "r.png"
    real.write_bytes(png(2, 2, 0))
    link = tmp_path / "l.png"
    link.symlink_to(real)
    assert run("heightmap-from-image", link, "--out", tmp_path / "a.json") == 1
    assert run("heightmap-from-image", tmp_path, "--out", tmp_path / "b.json") == 1


# -- validate ---------------------------------------------------------------------------------------


def test_validate_summarises_the_example_world(capsys):
    assert run("validate", ROOT / "config" / "world3d.json", "--strict") == 0
    out = capsys.readouterr().out
    assert "256 x 256 squares of 4 m" in out and "materials: grass" in out
    assert "tower.3ds x1" in out and "player shape: figure.3ds" in out
    assert "missing or unreadable files: 0" in out


def test_validate_lists_the_missing_files(tmp_path, capsys):
    (tmp_path / "config").mkdir()
    (tmp_path / "assets3d").mkdir()
    world = json.loads((ROOT / "config" / "world3d.json").read_text())
    (tmp_path / "config" / "world3d.json").write_text(json.dumps(world))
    for name in ("tower.3ds", "grass.png"):                  # only two of the files are there
        (tmp_path / "assets3d" / name).write_bytes(assets()[name])
    assert run("validate", tmp_path / "config" / "world3d.json") == 0
    out = capsys.readouterr().out
    assert "MISSING shape house.3ds" in out and "MISSING texture sand (terrain material)" in out
    assert "MISSING texture sky_fr" in out and "MISSING texture stone (used by tower.3ds)" in out
    assert "MISSING shape figure.3ds (playershape)" in out
    assert run("validate", tmp_path / "config" / "world3d.json", "--strict") == 2


def test_validate_reports_an_invalid_world_and_a_missing_file(tmp_path, capsys):
    bad = tmp_path / "w.json"
    bad.write_text('{"spawn": [0, 0, 1], "objects": 5}')
    assert run("validate", bad) == 1 and "INVALID" in capsys.readouterr().out
    assert run("validate", tmp_path / "absent.json") == 1


def test_validate_flags_an_unreadable_shape(tmp_path, capsys):
    (tmp_path / "assets3d").mkdir()
    (tmp_path / "assets3d" / "junk.3ds").write_bytes(b"not a shape at all")
    w = tmp_path / "w.json"
    w.write_text(json.dumps({"spawn": [0, 0, 1], "objects": [{"name": "J", "shape": "junk.3ds",
                                                              "position": [0, 0, 0]}]}))
    assert run("validate", w, "--root", tmp_path, "--strict") == 2
    assert "UNREADABLE shape junk.3ds" in capsys.readouterr().out


# -- convert-world ------------------------------------------------------------------------------------

SAMPLE = """# a small world
sun 0.4 0.6 -0.7 1 0.95 0.85 1 0.35 0.35 0.4 1
sky sky_fr,sky_rt,sky_bk,sky_lf,sky_up,sky_dn 900 0.7 0.75 0.85
skyoptions 1 1 0 0.5 0.6 0.8
terrain world/garden 8
water -1024 -1024 -19.5 2048 2048 20 water_surface 0
replicator DynamicGrass 0 0 0 6 20 40 g3d_blades.png
playershape player.3ds
spawn 40 -40 31
camera 0 -6 3 0 0 1 0
weapon3d Walker weapons/walker.gs2
object gate world/gate.dts 40 -30 30
object well well.3ds 44 -44 30 0 0 1 0.785
object barrel barrel.3ds 10 10 10 0 0 1 0 2 2 2
object well other.3ds 1 1 1
object bad thing.3ds 1 2
object nan thing.3ds nan 0 0
object far thing.3ds 1e999 0 0
objectfor bob secret x.3ds 1 1 1
portal 0 0 0 5 1 1 1
mystery line
"""


def test_convert_world_carries_over_what_maps_and_lists_the_rest(tmp_path, capsys):
    src = tmp_path / "w.txt"
    src.write_text(SAMPLE)
    out = tmp_path / "w.json"
    assert run("convert-world", src, "--out", out) == 0
    w = json.loads(out.read_text())
    assert w["spawn"] == [40, -40, 31] and w["camera"] == [0, -6, 3] and w["playershape"] == "player.3ds"
    assert w["sun"]["direction"] == [0.4, 0.6, -0.7] and w["sun"]["ambient"] == [0.35, 0.35, 0.4, 1.0]
    assert w["sky"]["textures"][4] == "sky_up" and w["sky"]["visibledistance"] == 900
    assert w["sky"]["fogcolor"] == [0.7, 0.75, 0.85] and w["sky"]["solidcolor"] == [0.5, 0.6, 0.8]
    names = [o["name"] for o in w["objects"]]
    assert names == ["gate", "well", "barrel"]
    assert w["objects"][0]["shape"] == "gate.dts"
    assert w["objects"][1]["rotation"] == [0, 0, 1, 0.785] and w["objects"][2]["scale"] == [2, 2, 2]
    parse_world3d(out.read_text())
    text = capsys.readouterr().out
    for dropped in ("terrain", "water", "replicator", "weapon3d", "objectfor", "portal", "mystery"):
        assert any(ln.startswith("  dropped line") and (": %s (no equivalent)" % dropped) in ln
                   for ln in text.splitlines()), dropped
    assert "dropped line 15: object - object name well is used twice" in text
    assert "dropped line 16: object - object needs a name, a shape and x y z" in text
    assert "dropped line 17: object - position has a non-finite number" in text
    assert "dropped line 18: object - position has a non-finite number" in text
    assert "dropped 11 lines" in text
    assert "shape folder dropped" in text and "skyoptions switches" in text and "camera rotation dropped" in text


def test_convert_world_defaults_a_missing_spawn(tmp_path, capsys):
    src = tmp_path / "w.txt"
    src.write_text("object a a.3ds 0 0 0\n")
    out = tmp_path / "w.json"
    assert run("convert-world", src, "--out", out) == 0
    assert json.loads(out.read_text())["spawn"] == [0, 0, 1] and "no spawn line" in capsys.readouterr().out


def test_convert_world_survives_absurd_counts(tmp_path, capsys):
    src = tmp_path / "w.txt"
    src.write_text("".join("object o%d s.3ds %d 0 0\n" % (i, i % 500) for i in range(5000)))
    out = tmp_path / "w.json"
    assert run("convert-world", src, "--out", out) == 0
    assert len(json.loads(out.read_text())["objects"]) == 1024
    assert "dropped 3976 lines" in capsys.readouterr().out
    many = tmp_path / "many.txt"
    many.write_text("# x\n" * (tools.MAX_TEXT_LINES + 1))
    assert run("convert-world", many, "--out", tmp_path / "m.json") == 1
    assert not (tmp_path / "m.json").exists()


def test_convert_world_refuses_oversize_input_binary_input_and_bad_outputs(tmp_path, monkeypatch, capsys):
    big = tmp_path / "big.txt"
    big.write_bytes(b"#" * (tools.MAX_TEXT_BYTES + 1))
    assert run("convert-world", big, "--out", tmp_path / "o.json") == 1
    binary = tmp_path / "bin.txt"
    binary.write_bytes(bytes(range(256)) * 20 + b"\nspawn 1 2 3\n")
    assert run("convert-world", binary, "--out", tmp_path / "b.json") == 0           # junk lines are dropped
    assert json.loads((tmp_path / "b.json").read_text())["spawn"] == [1, 2, 3]
    ok = tmp_path / "ok.txt"
    ok.write_text("spawn 0 0 1\n")
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (tmp_path / "ln.json").symlink_to(victim)
    assert run("convert-world", ok, "--out", tmp_path / "ln.json") == 1
    assert run("convert-world", ok, "--out", tmp_path / "gone" / "o.json") == 1
    assert run("convert-world", tmp_path / "absent.txt", "--out", tmp_path / "x.json") == 1
    assert victim.read_text() == "keep"
    # a spawn that no terrain-less world accepts is refused whole, not written half done
    far = tmp_path / "far.txt"
    far.write_text("spawn 99999999 0 0\n")
    capsys.readouterr()
    assert run("convert-world", far, "--out", tmp_path / "f.json") == 0
    text = capsys.readouterr().out
    assert "dropped line 1: spawn" in text and json.loads((tmp_path / "f.json").read_text())["spawn"] == [0, 0, 1]
    junk = capsys.readouterr()
    assert run("convert-world", binary, "--out", tmp_path / "b2.json") == 0
    listing = capsys.readouterr().out
    assert all(ord(c) < 127 for c in listing) and listing.count("dropped line") <= tools.MAX_LISTED + 1


def test_a_converted_world_validates(tmp_path):
    src = tmp_path / "w.txt"
    src.write_text(SAMPLE)
    out = tmp_path / "w.json"
    assert run("convert-world", src, "--out", out) == 0
    assert run("validate", out, "--root", tmp_path) == 0


# -- derive ----------------------------------------------------------------------------------------------


@pytest.mark.skipif(not (ROOT.parent / "funtimes-pygserver" / "world" / "chicken.gmap").is_file(),
                    reason="funtimes-pygserver is not here")
def test_derive_reports_the_object_counts_by_kind(capsys, tmp_path):
    out = tmp_path / "derived.json"
    assert run("derive", ROOT.parent / "funtimes-pygserver", "--source", "gmap:chicken", "--no-cache",
               "--out", out) == 0
    text = capsys.readouterr().out
    assert "objects in the scene:" in text and "objects: " in text and "(cap 900)" in text
    for kind in ("door", "sign", "chest", "house", "tree"):
        assert any(line.split()[:1] == [kind] for line in text.splitlines()), kind
    assert "blocking tiles" in text and "natural cliff" in text
    world = json.loads(out.read_text())
    assert 0 < len(world["objects"]) <= 900 and all(o["ground"] for o in world["objects"])
    names = [o["name"].lower() for o in world["objects"]]
    assert len(set(names)) == len(names)
