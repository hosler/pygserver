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
        else:
            # zlib builds may differ in the compressed bytes: the pixels must not.
            assert pixels(committed[name]) == pixels(data), name


def test_every_png_is_square_and_terrain_textures_are_256():
    for name, data in assets().items():
        if not name.endswith(".png"):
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
                 "wall.3ds": (0.8, 1.2), "signpost.3ds": (2.0, 2.6)}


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
