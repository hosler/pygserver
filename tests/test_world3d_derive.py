"""A 3D world derived from the 2D tiles (world3d/derive.py, derive_cache.py, the options)."""
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pygserver import tiletypes
from pygserver.config import ServerConfig
from pygserver.level import Level
from pygserver.world import World
from pygserver.world3d import derive, derive_cache, derive_objects, tilemap
from pygserver.world3d.config3d import World3DError, ground_height, parse_world3d
from pygserver.world3d.derive import (BLOCK, BORDER, GROUND, LAVA, SWAMP, WATER, DeriveInput, Segment)
from pygserver.world3d.tilemap import Window

REPO = Path(__file__).resolve().parents[2]
FUNTIMES = REPO / "funtimes-pygserver"


def tile_id_of(tile_type):
    return next(i for i in range(512) if tiletypes.TILE_TYPES[i] == tile_type)


def segment(fn):
    """A Segment from fn(lx, ly) -> tile type."""
    types = [fn(x, y) for y in range(64) for x in range(64)]
    return Segment([0] * 4096, types)


def flat(t=0):
    return segment(lambda x, y: t)


def build(segs, window=None, start=None, **kw):
    window = window or Window(0, 0, 1, 1)
    return derive.derive(DeriveInput(window, segs, start, **kw))


# -- the classes, orientation and the water mask ------------------------------------------------------


def test_the_water_mask_equals_the_water_tiles_and_the_rectangles_cover_exactly():
    pond = lambda x, y: 11 if 10 <= x < 20 and 5 <= y < 9 or (30 <= x < 33 and 40 <= y < 60) else 0
    d = build({(0, 0): segment(pond)})
    covered = [[False] * 256 for _ in range(256)]
    for i0, j0, w, h in d.water_cells:
        for j in range(j0, j0 + h):
            for i in range(i0, i0 + w):
                assert not covered[j][i]            # no overlaps
                covered[j][i] = True
    for j in range(256):
        for i in range(256):
            assert covered[j][i] == (d.classes[j][i] == WATER)
    # and the classes are the tile types, read through the window mapping
    w = d.window
    for ly in range(64):
        for lx in range(64):
            ci, cj = tilemap.tile_cell(w, lx, ly)
            assert (d.classes[cj][ci] == WATER) == (pond(lx, ly) == 11)


def test_the_north_edge_of_a_level_is_the_high_y_edge_in_3d():
    d = build({(0, 0): segment(lambda x, y: 11 if (x, y) == (5, 0) else 0)})
    i0, j0 = tilemap.tile_cell(d.window, 5, 0)
    assert d.classes[j0][i0] == WATER and d.classes[j0 - 1][i0] == GROUND   # the tile south of it is land
    x, y = i0 - 128 + 0.5, j0 - 128 + 0.5                       # the water tile's centre in 3D
    assert (x, y) == tilemap.world_to_3d(d.window, 5.5, 0.5)
    assert y > 0 and y == 31.5                                  # window origin (32, 32): row 0 is 31.5 m north


def test_water_is_lowered_and_land_is_not():
    d = build({(0, 0): segment(lambda x, y: 11 if 20 <= x < 40 and 20 <= y < 40 else 0)})
    assert min(map(min, d.heights)) == derive.H_WATER
    centre = ground_height(d.heights, 1, *tilemap.world_to_3d(d.window, 30.5, 30.5))
    far = ground_height(d.heights, 1, *tilemap.world_to_3d(d.window, 5.5, 5.5))
    assert centre == derive.H_WATER and far == 0.0


def test_every_unexplained_blocking_tile_rises_a_mass_with_its_slope_inside_it():
    def tiles(x, y):
        if 10 <= x < 16 and 10 <= y < 16:       # a 6 x 6 mass
            return 22
        if y == 40 and 5 <= x < 50:             # a wall, one tile thick
            return 22
        if 30 <= x < 32 and 30 <= y < 32:       # 2 x 2
            return 20
        return 0
    d = build({(0, 0): segment(tiles)}, objects=False)        # no object rules: only the terrain rule
    h = lambda lx, ly: ground_height(d.heights, 1, *tilemap.world_to_3d(d.window, lx + 0.5, ly + 0.5))
    assert h(12.5, 12.5) == pytest.approx(derive.H_PLATEAU)
    assert h(25.5, 40.0) == pytest.approx(derive.H_PLATEAU) and h(30.5, 30.5) == pytest.approx(derive.H_PLATEAU)
    ci, cj = tilemap.tile_cell(d.window, 12, 12)
    assert d.materials[cj][ci] == derive.ROCK
    assert d.plateau_cells == 36 + 45 + 4

    def spread(lx, ly):                         # corner heights of the cell holding 2D tile (lx, ly)
        i, j = tilemap.tile_cell(d.window, lx, ly)
        c = [d.heights[j + dj][i + di] for di in (0, 1) for dj in (0, 1)]
        return max(c) - min(c)
    # the mass: its outermost cells are the slope, the ground beside it stays flat
    assert spread(10, 12) == pytest.approx(derive.H_PLATEAU) and spread(9, 12) == 0.0
    assert spread(12, 12) == 0.0                # inside: the flat top
    # a line one tile wide stands full height; its slope is on the cells beside it
    assert spread(25, 40) == 0.0 and spread(25, 39) == pytest.approx(derive.H_PLATEAU)


def test_the_map_edge_is_a_ring_of_rock_where_the_sea_goes_on():
    d = build({(0, 0): segment(lambda x, y: 0)}, objects=False)
    i0, i1, j0, j1 = derive._window_cells(d.window)
    assert d.edge_cells == (i1 - i0 + 2 * derive.EDGE_RING) * (j1 - j0 + 2 * derive.EDGE_RING) - (i1 - i0) * (j1 - j0)
    assert d.classes[j0][i0 - 1] == derive.BLOCK and d.classes[j0][i0 - derive.EDGE_RING - 1] == derive.WATER
    # the ring's slope starts at the map's edge: the last cell of the map is flat ground
    assert {d.heights[j0 + 5][i0], d.heights[j0 + 5][i0 + 1]} == {0.0}
    assert d.heights[j0 + 5][i0 - 1] == derive.H_PLATEAU


def test_blocking_tile_types_are_the_bridges():
    from pygserver.world3d import bridge
    assert derive_objects.BLOCKING_TYPES == bridge.BLOCKING_TYPES
    assert derive.classify(4) == derive.classify(23) == derive.classify(22) == derive.BLOCK
    assert derive.classify(11) == derive.WATER and derive.classify(3) == derive.GROUND


def test_materials_sand_by_water_dirt_for_swamp_and_lava_grass_otherwise():
    def tiles(x, y):
        return {(10, 10): 11, (40, 40): 6, (50, 10): 12, (20, 40): 8}.get((x, y), 0)
    d = build({(0, 0): segment(tiles)})
    mat = lambda lx, ly: d.materials[tilemap.tile_cell(d.window, lx, ly)[1]][tilemap.tile_cell(d.window, lx, ly)[0]]
    assert mat(10, 10) == derive.SAND and mat(11, 11) == derive.SAND       # water and its shore
    assert mat(40, 40) == derive.DIRT and mat(50, 10) == derive.DIRT
    assert mat(20, 40) == derive.SAND                                       # type 8: near water
    assert mat(30, 30) == derive.GRASS
    d = build({(0, 0): Segment([7 if x == 3 else 0 for x in range(64)] * 64, [0] * 4096)},
              path_tiles=frozenset({7}))
    assert d.materials[tilemap.tile_cell(d.window, 3, 5)[1]][tilemap.tile_cell(d.window, 3, 5)[0]] == derive.DIRT
    assert derive.MATERIALS == ("grass", "sand", "rock", "dirt", "stone")


def test_cells_the_map_does_not_have_are_flat_border():
    d = build({(0, 0): flat()}, window=Window(0, 0, 2, 2))
    ci, cj = tilemap.tile_cell(d.window, 100, 100)
    assert d.classes[cj][ci] == BORDER                          # inside the window, no segment: flat ground
    assert d.heights[cj][ci] == 0 and d.materials[cj][ci] == derive.GRASS


def test_past_the_window_the_sea_goes_on_to_the_terrain_edge():
    """The terrain is 256 x 256 m; a smaller window (the whole map) leaves a frame, which is sea, whatever
    the window's own edge is (water or land)."""
    for edge in (11, 0):
        d = build({(0, 0): segment(lambda x, y: edge if min(x, y, 63 - x, 63 - y) == 0 else 0)})
        assert d.classes[0][0] == d.classes[255][255] == d.classes[0][255] == d.classes[255][0] == WATER
        assert all(d.classes[j][i] == WATER for j in (0, 10, 31) for i in range(256))
        assert d.heights[0][0] == derive.H_WATER and d.materials[0][0] == derive.SAND
        ci, cj = tilemap.tile_cell(d.window, 30, 30)
        assert d.classes[cj][ci] == GROUND and d.heights[cj][ci] == 0     # the window's own land is untouched
        assert d.water_blocks and sum(w * h for _, _, w, h in d.water_blocks) >= 256 * 256 - 64 * 64


def test_a_side_where_the_map_goes_on_keeps_its_land_border():
    """The map is 128 tiles wide and 64 tall and the window shows its west segment: east is land the window
    does not show, so it stays bare border; the other three sides are the end of the map, so sea."""
    d = build({(0, 0): flat()}, extent=(128, 64))
    ci, cj = tilemap.tile_cell(d.window, 63, 30)               # the window's east edge, mid height
    wi, _ = tilemap.tile_cell(d.window, 0, 30)
    assert d.classes[cj][ci + 5] == BORDER and d.classes[cj][wi - 5] == WATER
    assert d.classes[250][ci] == WATER and d.classes[5][ci] == WATER           # north and south of the window
    assert d.classes[250][255] == BORDER and d.classes[5][255] == BORDER       # the east frame is not sea, corners too


def test_the_window_edge_of_a_derived_world_is_unchanged_when_it_fills_the_terrain():
    d = build({(gx, gy): flat() for gx in range(4) for gy in range(4)}, window=Window(0, 0, 4, 4))
    assert all(c == GROUND for row in d.classes for c in row)


def test_the_spawn_is_the_start_position_in_3d():
    d = build({(0, 0): flat(), (1, 0): flat()}, window=Window(0, 0, 2, 1), start=(1, 0, 30.0, 30.5))
    assert d.spawn == tilemap.world_to_3d(d.window, 94.0, 30.5)
    assert d.spawn == (94.0 - 64.0, 32.0 - 30.5)
    assert build({(0, 0): flat()}, start=None).spawn == (0.0, 0.0)


def test_many_ponds_stay_inside_the_water_cap():
    ponds = lambda x, y: 11 if x % 4 == 0 and y % 4 == 0 else 0
    d = build({(0, 0): segment(ponds), (1, 0): segment(ponds)}, window=Window(0, 0, 2, 1))
    assert len(d.water_cells) > derive.MAX_WATERS and len(d.water_blocks) <= derive.MAX_WATERS
    assert d.notes
    for area in d.water_blocks:                                  # the blocks still cover the ponds
        assert area[2] >= 1 and area[3] >= 1
    inside = lambda i, j: any(a <= i < a + w and b <= j < b + h for a, b, w, h in d.water_blocks)
    assert all(inside(i, j) for i0, j0, w, h in d.water_cells[:3] for i in range(i0, i0 + w) for j in range(j0, j0 + h))


def test_the_derived_world_passes_the_same_validation_as_a_loaded_one():
    inp = DeriveInput(Window(0, 0, 1, 1), {(0, 0): segment(lambda x, y: 11 if x < 20 else (22 if y > 50 else 0))},
                      (0, 0, 30.0, 30.5))
    definition, d = derive.derive_world(inp)
    again = parse_world3d(derive.world_text(d))
    assert again.heights_info == definition.heights_info
    assert len(definition.scene.waters) >= 1 and definition.scene.terrain.square_size == 1
    broken = json.loads(derive.world_text(d))
    broken["terrain"]["heightmap"][0] = []
    with pytest.raises(World3DError):
        parse_world3d(json.dumps(broken))


def test_the_derivation_is_deterministic():
    f = lambda x, y: 11 if (x * 7 + y * 3) % 11 == 0 else (22 if x > 40 else 0)
    texts = {derive.world_text(build({(0, 0): segment(f)}, start=(0, 0, 3.0, 4.0))) for _ in range(3)}
    assert len(texts) == 1


def test_a_full_window_derives_within_the_time_budget():
    f = lambda x, y: 11 if (x // 8 + y // 8) % 3 == 0 else (22 if (x // 8 * y // 8) % 5 == 0 else 0)
    segs = {(gx, gy): segment(f) for gx in range(4) for gy in range(4)}
    started = time.perf_counter()
    definition, d = derive.derive_world(DeriveInput(Window(0, 0, 4, 4), segs, (1, 1, 30.0, 30.0)))
    assert time.perf_counter() - started < 5.0
    assert d.seconds < 3.0


# -- from a server's levels, and the cache -------------------------------------------------------------


def make_world(tmp_path, water_x=(10, 20), gmaps=("m.gmap",), **options):
    """A 2 x 1 gmap m.gmap of left.nw and right.nw under tmp_path/world, start in left.nw."""
    levels = tmp_path / "world"
    levels.mkdir(exist_ok=True)
    wid, blk = tile_id_of(11), tile_id_of(22)
    left = Level("left.nw")
    for y in range(10, 20):
        for x in range(*water_x):
            left.set_tile(x, y, wid)
    right = Level("right.nw")
    for y in range(30, 40):
        for x in range(30, 40):
            right.set_tile(x, y, blk)
    for lv in (left, right):
        (levels / lv.name).write_text(lv.serialize(), encoding="latin-1")
    (levels / "m.gmap").write_text('GRMAP001\nWIDTH 2\nHEIGHT 1\nLEVELNAMES\n"left.nw","right.nw"\nLEVELNAMESEND\n')
    config = ServerConfig(base_dir=str(tmp_path), levels_dir=str(levels), start_level="left.nw", start_x=30.0,
                          start_y=30.5, gmaps=list(gmaps), enable3d=True, world3dsource="gmap:m", **options)
    world = World(SimpleNamespace(config=config))
    return config, world, levels


def test_derive_from_a_gmap_reads_the_levels_through_the_tile_type_lookup(tmp_path):
    config, world, _ = make_world(tmp_path)
    loaded = derive_cache.load_derived(config, world, use_cache=False)
    d = loaded.derived
    assert d.window == Window(0, 0, 2, 1)
    for ly, lx in ((12, 12), (12, 25), (35, 5)):
        ci, cj = tilemap.tile_cell(d.window, lx, ly)
        assert (d.classes[cj][ci] == WATER) == (10 <= lx < 20 and 10 <= ly < 20)
    ci, cj = tilemap.tile_cell(d.window, 64 + 35, 35)
    assert d.classes[cj][ci] == BLOCK
    assert loaded.definition.scene.spawn[:2] == tilemap.world_to_3d(d.window, 30.0, 30.5)


def test_the_gmap_is_loaded_by_the_derive_when_the_server_has_not_yet(tmp_path):
    config, world, _ = make_world(tmp_path)
    assert world.get_gmap("m") is None
    derive_cache.load_derived(config, world, use_cache=False)
    assert world.get_gmap("m") is not None


def test_a_gmap_the_options_do_not_list_is_not_used(tmp_path):
    config, world, _ = make_world(tmp_path, gmaps=())
    with pytest.raises(derive.DeriveError, match="not loaded"):
        derive_cache.load_derived(config, world, use_cache=False)


def test_a_cache_hit_does_not_derive_and_is_validated(tmp_path, monkeypatch):
    config, world, levels = make_world(tmp_path)
    first = derive_cache.load_derived(config, world)
    assert not first.cache_hit and first.path is not None and first.path.parent == tmp_path / "cache3d"
    assert [p.name for p in (tmp_path / "cache3d").iterdir()] == [first.path.name]     # no temporary left
    monkeypatch.setattr(derive, "derive", lambda *a, **k: pytest.fail("the derive ran on a cache hit"))
    monkeypatch.setattr(derive, "load_input", lambda *a, **k: pytest.fail("levels were read on a cache hit"))
    second = derive_cache.load_derived(config, world)
    assert second.cache_hit and second.definition.heights_info == first.definition.heights_info


def test_the_key_follows_level_bytes_tables_options_and_the_version(tmp_path, monkeypatch):
    config, world, levels = make_world(tmp_path)
    plan = lambda: derive.plan_for(config, world)
    base = derive_cache.cache_key(plan(), config, world)
    assert derive_cache.cache_key(plan(), config, world) == base
    (levels / "right.nw").write_text((levels / "right.nw").read_text() + "\n", encoding="latin-1")
    changed = derive_cache.cache_key(plan(), config, world)
    assert changed != base
    config.world3dwindow = "0,0,1,1"
    assert derive_cache.cache_key(plan(), config, world) != changed
    config.world3dwindow = ""
    config.world3dpathtiles = "7"
    assert derive_cache.cache_key(plan(), config, world) != changed
    config.world3dpathtiles = ""
    config.newtilesets = True
    assert derive_cache.cache_key(plan(), config, world) != changed
    config.newtilesets = False
    monkeypatch.setattr(derive, "DERIVE_VERSION", derive.DERIVE_VERSION + 1)
    assert derive_cache.cache_key(plan(), config, world) != changed


def test_a_damaged_cache_file_is_not_trusted(tmp_path, caplog):
    config, world, _ = make_world(tmp_path)
    first = derive_cache.load_derived(config, world)
    first.path.write_text('{"terrain": 1, "spawn": [0, 0, 0]}')
    with caplog.at_level(logging.WARNING):
        again = derive_cache.load_derived(config, world)
    assert not again.cache_hit and "not usable" in caplog.text
    assert derive_cache.load_derived(config, world).cache_hit           # replaced by a good file


def test_a_symlinked_cache_folder_is_not_used(tmp_path):
    config, world, _ = make_world(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "cache3d").symlink_to("elsewhere")
    loaded = derive_cache.load_derived(config, world)
    assert loaded.path is None and list((tmp_path / "elsewhere").iterdir()) == []


def test_level_source_puts_the_level_in_the_middle(tmp_path):
    config, world, _ = make_world(tmp_path)
    config.world3dsource = "level:left.nw"
    d = derive_cache.load_derived(config, world, use_cache=False).derived
    assert d.window == Window(0, 0, 1, 1)
    ci, cj = tilemap.tile_cell(d.window, 12, 12)
    assert (ci, cj) == (12 + 128 - 32, 32 - 12 - 1 + 128) and d.classes[cj][ci] == WATER
    assert d.classes[0][0] == WATER                             # past the level the sea goes on


def test_the_configured_window_is_used(tmp_path):
    config, world, _ = make_world(tmp_path, world3dwindow="1,0,1,1")
    d = derive_cache.load_derived(config, world, use_cache=False).derived
    assert d.window == Window(1, 0, 1, 1) and d.notes          # the start is in segment 0: centre spawn
    assert d.spawn == (0.0, 0.0)


# -- the options and load_for_server -------------------------------------------------------------------


def test_the_options_parse_and_round_trip(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "serveroptions.txt").write_text(
        "enable3d = true\nworld3dsource = gmap:Chicken.gmap # note\nworld3dwindow = 0,1,2,2\nworld3dpathtiles = 5,6\n")
    c = ServerConfig.from_server_dir(str(tmp_path))
    assert (c.world3dsource, c.world3dwindow, c.world3dpathtiles) == ("gmap:Chicken.gmap", "0,1,2,2", "5,6")
    lines = c.option_lines()
    assert "world3dsource = gmap:Chicken.gmap" in lines and "world3dwindow = 0,1,2,2" in lines
    d = ServerConfig()
    assert d.world3dsource == "file" and d.world3dwindow == "" and not [
        l for l in d.option_lines() if l.startswith("world3d")]


@pytest.mark.parametrize("bad", ["", "gmap", "gmap:", "level:../x", "http://x", "map:x", "file:x"])
def test_a_malformed_source_is_refused(bad):
    if bad == "":
        assert tilemap.parse_source(bad) == ("file", "")
        return
    with pytest.raises(tilemap.WindowError):
        tilemap.parse_source(bad)


def test_a_missing_gmap_means_a_2d_only_start_with_a_clear_error(tmp_path, caplog):
    from pygserver.world3d import load_for_server
    config, world, _ = make_world(tmp_path)
    config.world3dsource = "gmap:nosuch"
    with caplog.at_level(logging.ERROR):
        assert load_for_server(SimpleNamespace(config=config, world=world)) is None
    assert "nosuch" in caplog.text and "3D is off" in caplog.text


def test_load_for_server_derives_for_a_gmap_source(tmp_path):
    from pygserver.world3d import load_for_server
    config, world, _ = make_world(tmp_path)
    server = SimpleNamespace(config=config, world=world, players={}, filesystem=None)
    w3d = load_for_server(server)
    assert w3d is not None and w3d.definition.scene.terrain is not None


def test_source_file_never_imports_the_derive_code():
    code = (
        "import sys\n"
        "from types import SimpleNamespace\n"
        "from pygserver.config import ServerConfig\n"
        "from pygserver.world3d import load_for_server\n"
        "c = ServerConfig.from_server_dir(%r); c.enable3d = True\n"
        "w = load_for_server(SimpleNamespace(config=c))\n"
        "assert w is not None and len(w.definition.scene.objects) > 5\n"
        "bad = [m for m in sys.modules if m.startswith('pygserver.world3d.derive') or m == 'pygserver.world3d.tilemap']\n"
        "assert not bad, bad\n" % str(REPO / "pygserver"))
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-600:]


# -- a real world ----------------------------------------------------------------------------------


@pytest.mark.skipif(not (FUNTIMES / "world" / "chicken.gmap").is_file(), reason="funtimes-pygserver is not here")
def test_the_funtimes_gmap_derives_in_time_and_agrees_with_its_tiles(tmp_path):
    config = ServerConfig.from_server_dir(str(FUNTIMES))
    config.enable3d, config.world3dsource = True, "gmap:chicken"
    config.base_dir = str(tmp_path)                 # the cache goes to scratch, not into the world
    world = World(SimpleNamespace(config=config))
    loaded = derive_cache.load_derived(config, world, use_cache=False)
    d = loaded.derived
    assert loaded.seconds < 5.0
    gmap = world.get_gmap("chicken")
    water = blocks = 0
    for (gx, gy), name in gmap.grid.items():
        level = world.get_level(name)
        tileset = derive.tileset_of(config, name)
        for ly in range(64):
            for lx in range(64):
                t = level.tile_type_at(lx, ly, tileset)
                ci, cj = tilemap.tile_cell(d.window, gx * 64 + lx, gy * 64 + ly)
                assert (d.classes[cj][ci] == WATER) == (t == 11)
                water += t == 11
    assert water > 1000
    outside = 256 * 256 - d.window.cols * d.window.rows * 64 * 64        # the sea past the window
    assert d.edge_cells > 0                                               # less its rock ring at the edge
    assert sum(w * h for _, _, w, h in d.water_cells) == water + outside - d.edge_cells
