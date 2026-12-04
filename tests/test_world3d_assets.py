"""The generated 3D content (``world3d/assets_gen.py``): deterministic, valid, and the committed
copy in ``assets3d/`` is what the generator makes."""
import functools
import os
import struct
import zlib
from pathlib import Path

import pytest

from pygserver.world3d import assets_gen
from pygserver.world3d.tools import read_png

_BUILD = assets_gen.build_assets
ASSET_DIR = Path(__file__).resolve().parent.parent / "assets3d"


@functools.lru_cache(maxsize=None)
def assets(seed=1):
    return _BUILD(seed)


def client_three_ds():
    """The client's strict ``.3ds`` reader, from the installed package or the sibling checkout."""
    import importlib
    import sys
    try:
        return importlib.import_module("pyreborn3d.content.three_ds")
    except ImportError:
        sibling = Path(__file__).resolve().parents[2] / "pyReborn"
        if (sibling / "pyreborn3d").is_dir():
            sys.path.append(str(sibling))
            try:
                return importlib.import_module("pyreborn3d.content.three_ds")
            except ImportError:
                pass
    pytest.skip("pyreborn3d is not importable")


def pixels(data):
    w, h, ch, pix = read_png(data)
    assert ch == 3
    return w, h, pix


def rgba(data):
    """(width, height, pixels) of an 8-bit RGBA PNG written with the Sub filter (what the generator makes)."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    at, idat, head = 8, b"", None
    while at < len(data):
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        body = data[at + 8:at + 8 + length]
        if kind == b"IHDR":
            head = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat += body
        at += 12 + length
    w, h, depth, ctype = head[:4]
    assert (depth, ctype) == (8, 6)
    raw, stride, out = zlib.decompress(idat), w * 4, bytearray()
    for y in range(h):
        row = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        assert raw[y * (stride + 1)] == 1
        for i in range(4, stride):
            row[i] = (row[i] + row[i - 4]) & 0xFF
        out += row
    return w, h, bytes(out)


def test_the_same_seed_gives_the_same_bytes_and_another_seed_another_texture():
    first = assets()
    again = assets_gen.build_assets(1)
    assert first == again
    assert assets_gen._grass(5, 64) != assets_gen._grass(6, 64)     # another seed, another texture


def test_the_committed_files_are_what_the_generator_makes():
    committed = {p.name: p.read_bytes() for p in ASSET_DIR.iterdir() if p.is_file()}
    generated = assets()
    assert sorted(committed) == sorted(generated)
    for name, data in generated.items():
        if name.endswith(".3ds"):
            assert committed[name] == data, name
        elif name == "tuft.png":
            assert rgba(committed[name]) == rgba(data), name
        else:
            # zlib builds may differ in the compressed bytes: the pixels must not.
            assert pixels(committed[name]) == pixels(data), name


def test_every_png_is_square_and_terrain_textures_are_256():
    for name, data in assets().items():
        if not name.endswith(".png") or name == "tuft.png":
            continue
        w, h, pix = pixels(data)
        assert w == h and w in (128, 256) and len(pix) == w * h * 3, name
        assert len(data) < 120_000, name
    for name in ("grass", "sand", "rock", "dirt", "stone"):
        assert pixels(assets()[name + ".png"])[0] == 256


@pytest.mark.parametrize("name", ["grass", "sand", "rock", "dirt", "wood", "stone", "roof", "leaves", "plaster", "water"])
def test_textures_tile(name):
    w, h, pix = pixels(assets()[name + ".png"])

    def col(x):
        return [pix[(y * w + x) * 3 + c] for y in range(h) for c in range(3)]

    def diff(a, b):
        return sum(abs(p - q) for p, q in zip(col(a), col(b))) / (h * 3)

    # The wrap-around step is no bigger than the biggest step between two neighbouring columns
    # inside the image (a brick or tile edge may sit right on the seam, so "no step" is too strict).
    inner = max(diff(x, x + 1) for x in range(0, w - 1))
    assert diff(w - 1, 0) <= inner * 1.05 + 2, (diff(w - 1, 0), inner)


def test_the_sky_faces_meet_at_their_edges():
    def edge(name, side):
        w, h, pix = pixels(assets()[name + ".png"])
        x = 0 if side == "l" else w - 1
        return [pix[(y * w + x) * 3 + c] for y in range(h // 2) for c in range(3)]

    ring = ["sky_fr", "sky_rt", "sky_bk", "sky_lf"]
    for a, b in zip(ring, ring[1:] + ring[:1]):
        left, right = edge(a, "r"), edge(b, "l")
        assert sum(abs(p - q) for p, q in zip(left, right)) / len(left) < 6, (a, b)
    # the zenith row of every side is plain sky blue, where the top face's border is too
    w, h, pix = pixels(assets()["sky_up.png"])
    assert pix[:3] == pix[(w - 1) * 3:(w - 1) * 3 + 3]


def test_encode_png_refuses_a_wrong_sized_buffer():
    with pytest.raises(ValueError):
        assets_gen.encode_png(4, 4, b"\x00" * 10)


def test_png_matches_a_second_decoder():
    pygame = pytest.importorskip("pygame")
    import io
    for name in ("grass.png", "sky_fr.png", "roof.png"):
        data = assets()[name]
        surf = pygame.image.load(io.BytesIO(data))
        w, h, pix = pixels(data)
        assert surf.get_size() == (w, h)
        assert pygame.image.tobytes(surf, "RGB") == pix


SHAPE_HEIGHTS = {"figure.3ds": (1.7, 1.9), "tower.3ds": (11.0, 14.0), "house.3ds": (4.5, 6.5),
                 "crate.3ds": (0.9, 1.1), "tree.3ds": (5.0, 8.0), "lantern.3ds": (2.3, 3.0),
                 "wall.3ds": (0.8, 1.2), "signpost.3ds": (2.0, 2.6),
                 # shapes of a world derived from 2D tiles
                 "bush.3ds": (0.8, 1.1), "boulder.3ds": (0.6, 1.0), "sign.3ds": (1.2, 1.6), "chest.3ds": (0.6, 1.0),
                 "marker.3ds": (0.05, 0.2), "blocker.3ds": (0.7, 1.1), "curb.3ds": (0.7, 1.0), "house2.3ds": (4.5, 6.0),
                 "house3.3ds": (5.0, 6.5), "house4.3ds": (3.0, 4.5)}


def test_shapes_parse_with_the_client_loader_and_have_sensible_size():
    three_ds = client_three_ds()
    names = set(assets())
    for name, (lo, hi) in SHAPE_HEIGHTS.items():
        data = assets()[name]
        assert len(data) < 8000, name
        shape = three_ds.parse_3ds(data)
        assert shape.parts and shape.dropped_faces == 0, name
        assert abs(shape.bounds_min[2]) < 1e-5, name              # base on the ground
        assert lo <= shape.bounds_max[2] <= hi, (name, shape.bounds_max)
        assert max(abs(shape.bounds_min[0]), abs(shape.bounds_max[0])) < 6, name
        for m in shape.materials:
            if m.texture:
                assert m.texture.lower() in names, (name, m.texture)
        for part in shape.parts:                                  # no face names a missing vertex
            assert int(part.indices.max()) < len(part.positions)


def test_the_tool_side_texture_scan_agrees_with_the_client_loader():
    from pygserver.world3d.tools import shape_textures
    three_ds = client_three_ds()
    for name in SHAPE_HEIGHTS:
        data = assets()[name]
        shape = three_ds.parse_3ds(data)
        assert sorted(shape_textures(data)) == sorted(m.texture for m in shape.materials if m.texture)


def test_the_figure_faces_plus_y():
    three_ds = client_three_ds()
    shape = three_ds.parse_3ds(assets()["figure.3ds"])
    nose = [p for p in shape.parts if p.mesh == "skin"][0].positions
    assert nose[:, 1].max() > 0.15 > abs(nose[:, 1].min()) - 0.01


def test_write_assets_writes_only_the_fixed_names(tmp_path, monkeypatch):
    monkeypatch.setattr(assets_gen, "build_assets", lambda seed=1: assets(seed))
    out = tmp_path / "out"
    written = assets_gen.write_assets(out)
    assert sorted(p.name for p in out.iterdir()) == sorted(assets()) == sorted(p.name for p in written)
    assert not [p for p in tmp_path.iterdir() if p != out]


DERIVED_SHAPES = ("bush.3ds", "boulder.3ds", "sign.3ds", "chest.3ds", "marker.3ds", "blocker.3ds",
                  "curb.3ds", "house2.3ds", "house3.3ds", "house4.3ds")


def test_the_derived_world_shapes_are_all_generated_and_small():
    for name in DERIVED_SHAPES + ("house.3ds", "tree.3ds", "wall.3ds"):
        assert name in assets() and len(assets()[name]) < 6000, name


def test_the_house_variants_share_the_footprint_the_derive_scales():
    """derive_objects scales every house shape by footprint / (6 x 5 m): walls, eaves and the front step of
    each variant stay within a metre of that."""
    three_ds = client_three_ds()
    for name in ("house.3ds", "house2.3ds", "house3.3ds", "house4.3ds"):
        shape = three_ds.parse_3ds(assets()[name])
        assert 3.0 <= shape.bounds_max[0] <= 3.6 and -3.6 <= shape.bounds_min[0] <= -3.0, name
        assert 2.5 <= shape.bounds_max[1] <= 3.3 and -3.3 <= shape.bounds_min[1] <= -2.5, name
        assert abs(shape.bounds_min[2]) < 1e-5, name


def test_the_curb_fills_its_unit_square_so_a_fitted_run_is_one_solid_wall():
    shape = client_three_ds().parse_3ds(assets()["curb.3ds"])
    assert tuple(shape.bounds_min[:2]) == pytest.approx((-0.5, -0.5)) and tuple(shape.bounds_max[:2]) == pytest.approx((0.5, 0.5))
    assert abs(shape.bounds_min[2]) < 1e-5


def test_the_marker_is_flat_and_carries_a_transparency_chunk():
    three_ds = client_three_ds()
    data = assets()["marker.3ds"]
    shape = three_ds.parse_3ds(data)
    assert shape.bounds_max[2] <= 0.11 and shape.bounds_max[0] == pytest.approx(0.5) == -shape.bounds_min[0]
    assert b"\x50\xa0" in data                                # the .3ds material transparency chunk (0xA050)
    assert b"\x50\xa0" not in assets()["house.3ds"]          # shapes without it are byte for byte as before


def test_the_tuft_is_a_transparent_card_of_blades_rising_from_the_bottom_edge():
    w, h, pix = rgba(assets()["tuft.png"])
    assert (w, h) == (128, 128) and len(pix) == w * h * 4
    alpha = pix[3::4]
    assert alpha[0] == 0 and alpha[w - 1] == 0                                  # the top corners are clear
    bottom = alpha[(h - 1) * w:]
    assert sum(1 for a in bottom if a > 128) > 10                               # blades are rooted at the bottom edge
    top = alpha[:8 * w]
    assert sum(1 for a in top if a > 128) < len(top) * 0.2                      # and thin out toward the top
    assert 0.12 < sum(1 for a in alpha if a > 128) / len(alpha) < 0.5           # a tuft, not a block or dust
    mid_bottom = (h - 2) * w + w // 2
    assert pix[mid_bottom * 4 + 1] > pix[mid_bottom * 4] and pix[mid_bottom * 4 + 1] > pix[mid_bottom * 4 + 2]   # green
    assert sum(1 for a in alpha if 0 < a < 255) > 100                           # soft edges for the cut-out
    assert len(assets()["tuft.png"]) < 40_000


def test_encode_png_rgba_refuses_a_wrong_sized_buffer():
    with pytest.raises(ValueError):
        assets_gen.encode_png_rgba(4, 4, b"\x00" * 48)
