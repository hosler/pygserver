"""The 2D <-> 3D coordinate contract (world3d/tilemap.py)."""
import pytest
from hypothesis import given, strategies as st

from pygserver.world3d import tilemap
from pygserver.world3d.tilemap import Window, WindowError

windows = st.builds(Window, st.integers(-50, 50), st.integers(-50, 50), st.integers(1, 4), st.integers(1, 4))
sixteenths = st.integers(-400_000, 400_000).map(lambda n: n / 16)


def test_the_axis_flip_is_one_named_constant_and_south_is_down():
    assert tilemap.Y_SIGN == -1
    w = Window(0, 0, 4, 4)
    north = tilemap.world_to_3d(w, 100.0, 0.0)[1]
    south = tilemap.world_to_3d(w, 100.0, 255.0)[1]
    assert north == 128.0 and south == -127.0 and north > south


def test_the_window_centre_is_the_origin():
    w = Window(0, 0, 4, 4)
    assert w.origin == (128.0, 128.0)
    assert tilemap.world_to_3d(w, 128.0, 128.0) == (0.0, 0.0)
    assert tilemap.world_to_3d(w, 0.0, 0.0) == (-128.0, 128.0)
    assert Window(0, 0, 3, 3).origin == (96.0, 96.0)
    assert Window(0, 0, 1, 1).origin == (32.0, 32.0)


@given(windows, sixteenths, sixteenths)
def test_2d_to_3d_to_2d_is_exact_on_the_wire_grid(w, wx, wy):
    assert tilemap.to_world(w, *tilemap.world_to_3d(w, wx, wy)) == (wx, wy)


@given(windows, st.floats(-1e5, 1e5), st.floats(-1e5, 1e5))
def test_3d_to_2d_to_3d_is_idempotent_after_one_quantisation(w, x, y):
    first = tilemap.world_to_3d(w, *tilemap.to_world(w, x, y))
    second = tilemap.world_to_3d(w, *tilemap.to_world(w, *first))
    assert second == first
    assert abs(first[0] - x) <= 1 / 32 + 1e-9 and abs(first[1] - y) <= 1 / 32 + 1e-9


def test_quantise_rounds_to_the_nearest_sixteenth_with_halves_up():
    q = tilemap.quantise
    assert q(0.0) == 0.0 and q(1 / 16) == 1 / 16
    assert q(1 / 32) == 1 / 16 and q(-1 / 32) == 0.0
    assert q(0.49 / 16) == 0.0 and q(-0.51 / 16) == -1 / 16


@given(windows, st.integers(-3000, 3000), st.integers(-3000, 3000))
def test_tile_and_cell_are_inverse(w, wx, wy):
    assert tilemap.cell_tile(w, *tilemap.tile_cell(w, wx, wy)) == (wx, wy)


def test_a_tile_cell_agrees_with_the_flipped_position():
    w = Window(0, 0, 4, 4)
    for wx, wy in ((0, 0), (255, 255), (100, 3), (3, 100)):
        ci, cj = tilemap.tile_cell(w, wx, wy)
        x, y = tilemap.world_to_3d(w, wx, wy + 1.0)       # the tile's south edge is its 3D lower edge
        assert (ci - 128, cj - 128) == (x, y)
    assert tilemap.tile_cell(w, 0, 0) == (0, 255)           # north-west tile: first column, last row


def test_negative_and_large_segment_indices():
    w = Window(-7, 9, 4, 4)
    assert w.origin == (-5 * 64.0, 11 * 64.0)
    wx, wy = tilemap.local_to_3d(w, 10.5, 3.25, -7, 9)
    assert (wx, wy) == (-7 * 64 + 10.5 + 5 * 64, -(9 * 64 + 3.25 - 11 * 64))
    big = Window(100000, -100000, 2, 2)
    assert tilemap.to_world(big, *tilemap.world_to_3d(big, 6400000.5, -6399999.25)) == (6400000.5, -6399999.25)


def test_to_world_clamps_to_the_gmap_extent():
    w = Window(0, 0, 3, 3)
    assert tilemap.to_world(w, -500, 500, (192, 192)) == (0.0, 0.0)
    assert tilemap.to_world(w, 500, -500, (192, 192)) == (192 - 1 / 16, 192 - 1 / 16)


def test_default_window():
    assert tilemap.default_window(3, 3, 1, 1) == Window(0, 0, 3, 3)
    assert tilemap.default_window(10, 10, 5, 5) == Window(4, 4, 4, 4)
    assert tilemap.default_window(10, 10, 0, 9) == Window(0, 6, 4, 4)
    assert tilemap.default_window(10, 2, None, None) == Window(4, 0, 4, 2)


def test_parse_window():
    assert tilemap.parse_window("2,3") == Window(2, 3, 4, 4)
    assert tilemap.parse_window(" 2, 3, 2, 1 ") == Window(2, 3, 2, 1)
    for bad in ("", "1", "1,2,3", "a,b", "0,0,5,1", "0,0,0,1"):
        with pytest.raises(WindowError):
            tilemap.parse_window(bad)
