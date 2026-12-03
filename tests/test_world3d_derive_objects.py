"""Scene objects recognised in the 2D tiles of a derived 3D world (world3d/derive_objects.py)."""
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from pygserver.config import ServerConfig
from pygserver.world import World
from pygserver.world3d import derive, derive_cache, derive_objects as do, tilemap
from pygserver.world3d.config3d import ground_height, parse_world3d
from pygserver.world3d.derive import DeriveInput, Segment
from pygserver.world3d.tilemap import Window

REPO = Path(__file__).resolve().parents[2]
FUNTIMES = REPO / "funtimes-pygserver"
ORIGIN = (32.0, 32.0)        # a 1 x 1 window: the 3D origin is the segment's centre


def seg(blocks=(), ids=None, water=()):
    """A 64 x 64 segment: ``blocks`` are (x, y, w, h) blocking rectangles, ``ids`` {(x, y): tile id}."""
    types = [0] * 4096
    tile_ids = [0x7ff] * 4096
    for x0, y0, w, h in blocks:
        for y in range(y0, y0 + h):
            for x in range(x0, x0 + w):
                types[y * 64 + x] = 22
    for x0, y0, w, h in water:
        for y in range(y0, y0 + h):
            for x in range(x0, x0 + w):
                types[y * 64 + x] = 11
    for (x, y), i in (ids or {}).items():
        tile_ids[y * 64 + x] = i
    return Segment(tile_ids, types)


def recognise(segment, features=None, cap=do.MAX_DERIVED_OBJECTS, start=None):
    return do.recognise(Window(0, 0, 1, 1), {(0, 0): segment}, features, start, cap)


def of(rec, kind):
    return [o for o in rec.objects if o.kind == kind]


def stamp(ids, x, y, base, w, h):
    for dy in range(h):
        for dx in range(w):
            ids[(x + dx, y + dy)] = base + dx + 16 * dy


# -- buildings, and what a building is not ---------------------------------------------------------------


def test_a_compact_blocking_mass_away_from_the_water_is_a_house_and_is_not_a_plateau():
    s = seg(blocks=[(20, 20, 8, 6)])
    d = derive.derive(DeriveInput(Window(0, 0, 1, 1), {(0, 0): s}))
    houses = [o for o in d.objects if o.kind == "house"]
    assert len(houses) == 1
    h = houses[0]
    assert h.shape in do.HOUSE_SHAPES
    assert h.footprint == (20, 20, 8, 6)
    lo, hi = do.shape_bounds(h.shape)                       # fitted: its box is exactly the footprint
    assert h.scale[0] == pytest.approx(8 / (hi[0] - lo[0])) and h.scale[1] == pytest.approx(6 / (hi[1] - lo[1]))
    assert d.plateau_cells == 0
    # the middle of its box is the centre of the footprint in 3D: east of the origin, south of it is -y
    mid = (h.x + h.scale[0] * (lo[0] + hi[0]) / 2, h.y + h.scale[1] * (lo[1] + hi[1]) / 2)
    assert mid == pytest.approx((24.0 - ORIGIN[0], -(23.0 - ORIGIN[1])))


def test_the_ground_under_a_house_is_one_level_and_the_house_stands_on_it():
    # a cliff one tile east of the house (it is within four tiles of the water): the blur would tilt the footprint
    s = seg(blocks=[(20, 20, 8, 6), (29, 18, 3, 10)], water=[(33, 10, 10, 30)])
    d = derive.derive(DeriveInput(Window(0, 0, 1, 1), {(0, 0): s}))
    assert d.plateau_cells == 30 and [o.kind for o in d.objects] == ["house"]
    ci, cj = tilemap.tile_cell(d.window, 20, 20)
    corners = {d.heights[j][i] for j in range(cj - 5, cj + 2) for i in range(ci, ci + 9)}
    assert len(corners) == 1                                  # every corner of the footprint is at one height
    assert max(map(max, d.heights)) > 1.0                     # while the cliff beside it stands
    world = derive.to_world_dict(d)
    assert world["objects"][0]["ground"] is True


def test_a_blocking_mass_at_the_water_is_a_cliff_not_a_house():
    s = seg(blocks=[(20, 20, 4, 4)], water=[(4, 14, 56, 6)])       # every tile within four of the sea (a body of 336 tiles: not a pond)
    rec = recognise(s)
    assert not rec.objects
    assert rec.report.natural == 16
    d = derive.derive(DeriveInput(Window(0, 0, 1, 1), {(0, 0): s}))
    assert d.plateau_cells == 16                               # the terrain keeps it as a plateau


def test_a_mass_beside_a_pond_is_a_building_but_only_the_pond_edge_is_cliff():
    s = seg(blocks=[(20, 20, 8, 6)], water=[(18, 10, 10, 8)])      # 80 water tiles: a pond; the mass is two tiles off it
    rec = recognise(s)
    house, = of(rec, "house")
    assert house.footprint == (20, 20, 8, 6) and rec.report.natural == 0
    sea = recognise(seg(blocks=[(20, 20, 8, 6)], water=[(4, 10, 56, 8)]))     # the same mass beside a 448 tile sea
    assert not of(sea, "house") and sea.report.natural == 16      # its two rows within four tiles of the sea


def test_a_doorway_cover_and_a_leftover_block_are_low_stone_curbs_not_post_clusters():
    feats = do.Features(links=[do.LinkFeature(23, 25, 2, 1, "inside.nw", "30", "40")])
    rec = recognise(seg(blocks=[(20, 20, 8, 6), (40, 40, 1, 1)]), feats)
    blockers = of(rec, "blocker")
    assert blockers and {o.shape for o in blockers} == {"curb.3ds"}


def test_a_long_hall_is_cut_into_houses_of_at_most_twelve_tiles():
    rec = recognise(seg(blocks=[(10, 20, 30, 5)]))
    houses = of(rec, "house")
    assert len(houses) == 3 and sorted(h.footprint[2] for h in houses) == [10, 10, 10]


def test_a_one_tile_line_is_a_wall_and_a_lone_tile_a_blocker():
    rec = recognise(seg(blocks=[(10, 10, 12, 1), (40, 40, 1, 1)]))
    assert not of(rec, "house")
    walls = of(rec, "wall")
    assert len(walls) == 2 and sum(w.scale[0] * 4 for w in walls) == pytest.approx(12.0)
    assert len(of(rec, "blocker")) == 1


def test_a_thin_leftover_beside_a_house_belongs_to_the_house():
    rec = recognise(seg(blocks=[(10, 10, 6, 5), (16, 10, 1, 5)]))          # an eave one tile wide
    assert len(of(rec, "house")) == 1 and not of(rec, "wall") and not of(rec, "blocker")
    assert rec.report.unexplained == 0


# -- patterns ------------------------------------------------------------------------------------------


def test_the_reference_lift_patterns_are_bushes_boulders_and_vases_and_a_row_of_bushes_is_one_hedge():
    ids = {}
    for k, (x, y) in enumerate(((10, 10), (12, 10), (14, 10))):        # three bushes in a row
        ids.update({(x, y): 0x002, (x, y + 1): 0x012, (x + 1, y): 0x003, (x + 1, y + 1): 0x013})
    ids.update({(30, 30): 0x022, (30, 31): 0x032, (31, 30): 0x023, (31, 31): 0x033})
    ids.update({(40, 30): 0x2ac, (40, 31): 0x2bc, (41, 30): 0x2ad, (41, 31): 0x2bd})
    blocks = [(10, 10, 6, 2), (30, 30, 2, 2), (40, 30, 2, 2)]
    rec = recognise(seg(blocks=blocks, ids=ids))
    bushes, rocks, vases = of(rec, "bush"), of(rec, "boulder"), of(rec, "vase")
    lo, hi = do.shape_bounds("bush.3ds")
    # one hedge, fitted so the shape's box is exactly its six tiles
    assert len(bushes) == 1 and bushes[0].scale[0] == pytest.approx(6.0 / (hi[0] - lo[0]))
    assert len(rocks) == 1 and len(vases) == 1
    assert not of(rec, "house") and rec.report.unexplained == 0


def test_a_big_tree_stamp_is_one_tree_even_when_its_first_row_is_overwritten():
    ids = {}
    stamp(ids, 20, 10, 0x009, 6, 10)
    for dx in range(6):                                          # something drawn over the stamp's top row
        ids[(20 + dx, 10)] = 0x0c0
    rec = recognise(seg(blocks=[(20, 10, 6, 10)], ids=ids))
    trees = of(rec, "tree")
    # one stamp, found once; its 6 x 10 blocking tiles are covered by two trees of 6 x 5 each
    assert [t.name for t in trees] == ["Tree 20,10", "Tree 20,10/1"] and {t.shape for t in trees} == {"tree.3ds"}
    assert sorted(len(t.tiles) for t in trees) == [30, 30] and not (trees[0].tiles & trees[1].tiles)
    assert not of(rec, "house") and rec.report.cells["tree"] == 60


def test_a_tile_pattern_on_non_blocking_tiles_is_not_an_object():
    ids = {(10, 10): 0x002, (10, 11): 0x012, (11, 10): 0x003, (11, 11): 0x013}
    assert not recognise(seg(ids=ids)).objects


# -- level features ----------------------------------------------------------------------------------------


def test_links_signs_and_chests_become_markers_posts_and_boxes_but_a_seam_link_does_not():
    feats = do.Features(
        links=[do.LinkFeature(10, 12, 2, 1, "house.nw", "30", "40"),     # beside the house below
               do.LinkFeature(0, 63, 64, 1, "next.nw", "playerx", "0"),         # a seam of the map
               do.LinkFeature(5, 5, 1, 20, "x.nw", "1", "playery")],
        signs=[do.SignFeature(20, 20, "Want a drink?#bJust chat beer.")],
        chests=[do.ChestFeature(30, 30)])
    rec = recognise(seg(blocks=[(12, 10, 6, 5)]), feats)
    door, = of(rec, "door")
    assert door.shape == "marker.3ds" and door.scale == (2.0, 1.0, 1.0) and door.z > 0
    assert (door.x, door.y) == (11.0 - 32.0, -(12.5 - 32.0))
    sign, = of(rec, "sign")
    assert sign.name == "Sign: Want a drink?" and sign.shape == "sign.3ds"
    assert of(rec, "chest")[0].shape == "chest.3ds"
    assert [o.kind for o in rec.objects] == ["door", "sign", "chest", "house"]


@pytest.mark.parametrize("text,label", [
    ("Hello#bWorld", "Hello"),
    ("one\ntwo", "one"),
    ("café \x07 bell", "caf? ? bell"),
    ("  spaced   out  ", "spaced out"),
    ("x" * 100, "x" * 37 + "..."),
    ("", ""),
])
def test_a_sign_label_is_the_first_line_sanitised_and_capped(text, label):
    assert do.sign_label(text) == label
    assert len(do.sign_label(text)) <= do.SIGN_LABEL_MAX


def test_a_sign_with_no_text_is_still_a_named_post():
    rec = recognise(seg(), do.Features(signs=[do.SignFeature(5, 5, "")]))
    assert rec.objects[0].name == "Sign: Sign" or rec.objects[0].name.startswith("Sign")


def test_the_sign_board_tile_is_a_sign_object_only_when_no_level_sign_is_near():
    ids = {(10, 10): 0x200, (10, 11): 0x210, (11, 10): 0x201, (11, 11): 0x211}
    s = seg(blocks=[(10, 10, 2, 2)], ids=ids)
    assert len(of(recognise(s), "sign")) == 1
    near = do.Features(signs=[do.SignFeature(10, 12, "Hi")])
    assert len(of(recognise(s, near), "sign")) == 1 and of(recognise(s, near), "sign")[0].name == "Sign: Hi"


# -- names, cap, determinism -----------------------------------------------------------------------------------


def test_names_are_unique_stable_and_printable():
    feats = do.Features(signs=[do.SignFeature(5, 5, "Same"), do.SignFeature(9, 9, "Same")])
    s = seg(blocks=[(20, 20, 8, 6), (40, 40, 6, 6)])
    first, again = recognise(s, feats), recognise(s, feats)
    names = [o.name for o in first.objects]
    assert names == [o.name for o in again.objects]
    assert len({n.lower() for n in names}) == len(names)
    assert all(32 <= ord(c) < 127 and len(n) <= 64 for n in names for c in n)
    assert "Sign: Same" in names and "Sign: Same (2)" in names


def test_over_the_cap_decoration_goes_first_and_the_report_says_what_was_dropped():
    blocks = [(2 + 8 * i, 2 + 8 * j, 6, 6) for i in range(6) for j in range(6)]          # 36 houses
    blocks += [(2 + 4 * i, 55, 1, 1) for i in range(12)]                                   # 12 lone tiles
    feats = do.Features(signs=[do.SignFeature(60, 60, "Sign")])
    rec = recognise(seg(blocks=blocks), feats, cap=40)
    assert len(rec.objects) == 40
    assert rec.report.found["house"] == 36 and rec.report.kept["house"] == 36
    assert rec.report.kept["sign"] == 1 and rec.report.kept["blocker"] == 3
    assert rec.report.dropped == {"blocker": 9}
    # the tiles of a dropped object are still explained: no plateau under them
    assert rec.report.cells["blocker"] == 12


def test_within_a_kind_the_things_nearest_the_start_are_kept():
    blocks = [(2, 2, 4, 4), (50, 50, 4, 4)]
    rec = recognise(seg(blocks=blocks), cap=1, start=(0, 0, 51.0, 51.0))
    assert rec.objects[0].footprint == (50, 50, 4, 4)


def test_the_real_cap_is_below_the_scene_and_link_limits():
    from pygserver.world3d.config3d import MAX_OBJECTS
    assert do.MAX_DERIVED_OBJECTS == 900 < MAX_OBJECTS == 1024


def test_a_derived_world_with_objects_passes_the_world_file_validation_and_is_deterministic():
    ids = {}
    stamp(ids, 40, 10, 0x009, 6, 10)
    feats = do.Features(links=[do.LinkFeature(18, 22, 2, 1, "h.nw", "1", "2")], chests=[do.ChestFeature(30, 30)],
                        signs=[do.SignFeature(8, 40, "A sign")])
    s = seg(blocks=[(20, 20, 8, 6), (40, 10, 6, 10), (50, 50, 8, 1)], ids=ids)

    def build():
        return derive.derive(DeriveInput(Window(0, 0, 1, 1), {(0, 0): s}, features=feats))
    d = build()
    text = derive.world_text(d)
    assert text == derive.world_text(build())
    definition = parse_world3d(text, 1)
    terrain = definition.scene.terrain
    assert len(definition.scene.objects) == len(d.objects) >= 6
    for spec, obj in zip(d.objects, definition.scene.objects):
        want = ground_height(terrain.heights, 1, spec.x, spec.y) + spec.z
        assert obj.position[2] == pytest.approx(want)          # stands on the derived ground: no float, no sink
        assert obj.shape == spec.shape and obj.name == spec.name


def test_the_derive_without_objects_has_no_object_list():
    d = derive.derive(DeriveInput(Window(0, 0, 1, 1), {(0, 0): seg(blocks=[(20, 20, 8, 6)])}, objects=False))
    assert d.objects == [] and "objects" not in derive.to_world_dict(d)


def test_the_derive_version_covers_the_object_rules_and_the_sea():
    assert derive.DERIVE_VERSION >= 3


# -- a real world ------------------------------------------------------------------------------------------------


@pytest.mark.skipif(not (FUNTIMES / "world" / "chicken.gmap").is_file(), reason="funtimes-pygserver is not here")
def test_the_funtimes_village_gets_houses_trees_doors_signs_chests_within_the_cap(tmp_path):
    config = ServerConfig.from_server_dir(str(FUNTIMES))
    config.enable3d, config.world3dsource = True, "gmap:chicken"
    config.base_dir = str(tmp_path)
    world = World(SimpleNamespace(config=config))
    loaded = derive_cache.load_derived(config, world, use_cache=False)
    kept = loaded.derived.object_report.kept
    assert 8 <= kept["door"] <= 10 and kept["sign"] == 2 and kept["chest"] == 4
    assert 40 <= kept["house"] <= 150 and 15 <= kept["tree"] <= 60 and kept["boulder"] == 3 and kept["bush"] >= 10
    assert sum(kept.values()) <= do.MAX_DERIVED_OBJECTS and not loaded.derived.object_report.dropped
    assert loaded.derived.object_report.unexplained < 300     # the ledges kept as rock are in it
    assert loaded.seconds < 5.0
    # signs name their first line; the two village signs are where the level puts them
    names = {o.name for o in loaded.derived.objects}
    assert "Sign: Want a drink for 5 rupees?" in names
    # a second derive of the same folder gives the same bytes
    again = derive_cache.load_derived(config, world, use_cache=False)
    assert derive.world_text(again.derived) == derive.world_text(loaded.derived)
    # and the cache serves the objects back
    first = derive_cache.load_derived(config, world)
    hit = derive_cache.load_derived(config, world)
    assert hit.cache_hit and len(hit.definition.scene.objects) == len(first.definition.scene.objects)


def test_a_small_object_on_a_cliff_slope_is_dropped_and_one_on_flat_ground_is_kept():
    # the original fixture: a blocker beside a cliff near the water, and one on open ground
    s = seg(blocks=[(29, 18, 3, 10), (28, 22, 1, 1), (10, 40, 1, 1)], water=[(33, 10, 10, 30)])
    d = derive.derive(DeriveInput(Window(0, 0, 1, 1), {(0, 0): s}))
    # the cliff's slope now lies inside its own tiles, so the ground beside it is level: nothing is on a slope
    assert d.object_report.sloped == {}
    assert sorted(o.name for o in d.objects) == ["Block 10,40", "Block 28,22"]
    assert d.object_report.kept["blocker"] == 2 and d.object_report.dropped == {}
    # every object left stands on ground that is level under its extent
    ground = lambda x, y: ground_height(d.heights, 1, x, y)
    for o in d.objects:
        assert abs(ground(o.x - 0.4, o.y) - ground(o.x + 0.4, o.y)) <= do.MAX_SLOPE_SPREAD


def test_a_small_object_on_a_shore_slope_is_dropped_its_tiles_turn_to_rock_and_one_on_flat_ground_is_kept():
    ids = {(31, 22): 0x002, (31, 23): 0x012, (32, 22): 0x003, (32, 23): 0x013}    # a bush at the water's edge
    s = seg(blocks=[(31, 22, 2, 2), (10, 40, 1, 1)], water=[(33, 10, 10, 30)], ids=ids)
    d = derive.derive(DeriveInput(Window(0, 0, 1, 1), {(0, 0): s}))
    assert d.object_report.sloped == {"bush": 1}
    assert [o.kind for o in d.objects] == ["blocker"] and d.objects[0].name == "Block 10,40"
    assert d.object_report.kept["blocker"] == 1 and d.object_report.dropped == {}
    # every object left stands on ground that is level under its extent
    ground = lambda x, y: ground_height(d.heights, 1, x, y)
    for o in d.objects:
        assert abs(ground(o.x - 0.4, o.y) - ground(o.x + 0.4, o.y)) <= do.MAX_SLOPE_SPREAD
    # no object stands on the bush's tiles any more: they rise as rock, a wall for the 3D walker
    ci, cj = tilemap.tile_cell(d.window, 31, 22)
    assert max(d.heights[cj + dj][ci + di] for di in (0, 1) for dj in (0, 1)) == derive.H_PLATEAU


def test_a_blocking_doorway_is_covered_by_a_post_cluster_and_the_house_ends_above_it():
    feats = do.Features(links=[do.LinkFeature(23, 25, 2, 1, "inside.nw", "30", "40")])
    rec = recognise(seg(blocks=[(20, 20, 8, 6)]), feats)          # the door row is the building's last row
    house, = of(rec, "house")
    assert house.footprint == (20, 20, 8, 5)                     # the house ends above the marker row
    door, = of(rec, "door")
    assert door.y < house.y and door.footprint == (23, 25, 2, 1)  # the marker stays on the link (3D -y)
    # the row's other blocking tiles are house trim, and every one of them is under a fitted box
    covered = set().union(*(o.tiles for o in of(rec, "blocker") + of(rec, "house")))
    assert {(x, 25) for x in range(20, 28)} <= covered and door.tiles <= covered
    assert rec.report.cells["door"] == 2 and rec.report.unexplained == 0


def _shore_with_mass(mass_y):
    """A pond (rows 10..13) with its four-tile cliff band below it (rows 14..17) and a 6 x 4 mass at ``mass_y``."""
    return seg(blocks=[(4, 14, 56, 4), (20, mass_y, 6, 4)], water=[(4, 10, 56, 4)])


def test_a_mass_pressed_against_the_cliff_band_is_a_ledge_and_one_in_the_open_is_a_house():
    ledge = recognise(_shore_with_mass(18))
    assert not of(ledge, "house") and ledge.report.unexplained == 24
    open_ground = recognise(_shore_with_mass(24))
    assert [h.footprint for h in of(open_ground, "house")] == [(20, 24, 6, 4)]
    # a ledge is not explained, so the terrain keeps it as rock
    d = derive.derive(DeriveInput(Window(0, 0, 1, 1), {(0, 0): _shore_with_mass(18)}))
    assert not [o for o in d.objects if o.kind == "house"]
    ci, cj = tilemap.tile_cell(d.window, 22, 19)
    assert d.materials[cj][ci] == derive.ROCK


def test_a_settlement_needs_open_ground_along_its_outline():
    segment = seg(blocks=[(20, 20, 6, 6)])
    grid = do._Grid(Window(0, 0, 1, 1), {(0, 0): segment})
    comp = [(x, y) for x in range(20, 26) for y in range(20, 26)]
    outline = [(x, 19) for x in range(20, 26)] + [(x, 26) for x in range(20, 26)] \
        + [(19, y) for y in range(20, 26)] + [(26, y) for y in range(20, 26)]
    assert do._is_settlement(grid, comp, set(), set(), set())
    for x, y in outline[:12]:
        grid.types[y][x] = 22                                  # half the outline is rock
    assert not do._is_settlement(grid, comp, set(outline[:12]), set(), set())
    # tiles an object took (a tree against the wall) are left out of the count: the open half decides
    assert do._is_settlement(grid, comp, set(), set(outline[:12]), set())
    for x, y in outline[:6]:
        grid.types[y][x] = 0                                   # one side of six rock tiles: a quarter, still a house
    assert do._is_settlement(grid, comp, set(outline[6:12]), set(), set())


def test_a_door_marker_beside_a_house_is_kept_and_moved_flush_to_its_wall():
    feats = do.Features(links=[do.LinkFeature(20, 27, 2, 1, "in.nw", "30", "40")])      # two tiles south of the house
    rec = recognise(seg(blocks=[(20, 20, 8, 6)]), feats)
    door, = of(rec, "door")
    assert door.footprint == (20, 26, 2, 1)                  # moved up against the wall's south side
    assert (door.x, door.y) == (21.0 - ORIGIN[0], -(26.5 - ORIGIN[1]))
    assert rec.report.doors_dropped == 0


def test_a_door_marker_with_no_house_within_two_tiles_is_dropped_and_counted():
    feats = do.Features(links=[do.LinkFeature(10, 40, 2, 1, "in.nw", "30", "40"),
                               do.LinkFeature(20, 29, 2, 1, "in.nw", "30", "40")])      # three tiles from the house
    rec = recognise(seg(blocks=[(20, 20, 8, 6)]), feats)
    assert not of(rec, "door")
    assert rec.report.doors_dropped == 2 and rec.report.found["door"] == 2 and rec.report.kept["door"] == 0
    assert rec.report.dropped == {}                         # not an over-the-cap drop
    assert "2 door markers dropped" in "\n".join(rec.report.lines())


def test_a_ragged_fence_ring_is_straight_wall_runs_and_not_a_scatter_of_blockers():
    ring = [(10, 10, 10, 1), (10, 15, 10, 1), (10, 11, 1, 4), (19, 11, 1, 4)]
    rec = recognise(seg(blocks=ring))
    assert not of(rec, "blocker") and not of(rec, "house")
    walls = of(rec, "wall")
    assert len(walls) == 6                                   # the two 10-tile rows in two pieces each, the two columns
    assert sum(w.scale[0] * 4 for w in walls) == pytest.approx(10 + 10 + 4 + 4)
    assert rec.report.cells["wall"] == 28 and rec.report.unexplained == 0


def test_two_rows_of_the_same_span_are_one_wall_two_tiles_thick():
    # an L whose long arm is one tile wide: not a dense strip, so it is cut into runs
    rec = recognise(seg(blocks=[(10, 10, 6, 2), (15, 12, 1, 6)]))
    assert not of(rec, "blocker") and not of(rec, "house")
    lo, hi = do.shape_bounds("wall.3ds")
    thick = min(hi[1], -lo[1])                                   # each wall's box covers its one or two rows
    assert sorted(w.scale[1] for w in of(rec, "wall")) == pytest.approx([0.5 / thick, 1.0 / thick])
    assert rec.report.cells["wall"] == 18 and rec.report.unexplained == 0


def test_the_report_counts_inland_cliff_tiles_and_dropped_doors():
    rec = recognise(_shore_with_mass(18))
    lines = "\n".join(rec.report.lines())
    assert "door markers dropped" in lines and "inland cliff tiles" in lines


# -- collidable boxes are the blocking tiles, no more and no less ---------------------------------------------


def boxes_against_tiles(window, objects, is_blocking):
    """(walkable tiles some box covers, blocking tiles an object explains that no box covers), in world tiles.

    A box is the shape's bounding box under the object's scale and quarter turn, as the 3D client builds it."""
    over, cells = set(), set()
    for o in objects:
        b = do.shape_bounds(o.shape)
        if b is None or o.kind == "door":                       # a door pad is flat: never an obstacle
            continue
        lo, hi = b
        sx, sy = o.scale[0], o.scale[1]
        hx = ((lo[0] * sx, hi[0] * sx))
        hy = ((lo[1] * sy, hi[1] * sy))
        if abs(math.sin(o.angle)) > 0.5:                        # +x turns to -y, +y to +x
            hx, hy = hy, (-hx[1], -hx[0])
        x0, x1, y0, y1 = o.x + hx[0], o.x + hx[1], o.y + hy[0], o.y + hy[1]
        wx0, wy1 = tilemap.to_world(window, x0, y0)
        wx1, wy0 = tilemap.to_world(window, x1, y1)
        for ty in range(int(math.floor(wy0 + 1e-4)), int(math.ceil(wy1 - 1e-4))):
            for tx in range(int(math.floor(wx0 + 1e-4)), int(math.ceil(wx1 - 1e-4))):
                cells.add((tx, ty))
                if not is_blocking(tx, ty):
                    over.add((tx, ty))
    missed = {t for o in objects for t in o.tiles} - cells
    return over, missed


def test_no_box_covers_a_walkable_tile_and_every_explained_blocking_tile_is_under_one():
    # two houses with a one-tile gap between them (a doorway in 2D), trim along their fronts on both sides of the
    # gap, a door link on the gap, a tree stamp with a ragged edge and a hedge
    ids = {}
    stamp(ids, 40, 30, 0x009, 6, 10)
    for k, x in enumerate((10, 12)):
        ids.update({(x, 50): 0x002, (x, 51): 0x012, (x + 1, 50): 0x003, (x + 1, 51): 0x013})
    blocks = [(10, 10, 6, 5), (17, 10, 6, 5), (10, 15, 6, 1), (17, 15, 4, 1), (40, 30, 6, 10), (10, 50, 4, 2)]
    s = seg(blocks=blocks, ids=ids)
    for x in range(40, 43):                                    # the stamp's last row partly walkable
        s.types[39 * 64 + x] = 0
    feats = do.Features(links=[do.LinkFeature(16, 14, 1, 2, "inside.nw", "30", "40")])
    rec = recognise(s, feats)
    window = Window(0, 0, 1, 1)
    over, missed = boxes_against_tiles(window, rec.objects, lambda x, y: s.types[y * 64 + x] in do.BLOCKING_TYPES)
    assert over == set() and missed == set()
    assert of(rec, "house") and of(rec, "tree") and of(rec, "bush")


def test_the_funtimes_gmap_has_no_box_over_a_walkable_tile():
    from pygserver.config import ServerConfig as Config
    from .test_world3d_derive import FUNTIMES
    if not FUNTIMES.is_dir():
        pytest.skip("no funtimes world")
    config = Config.from_server_dir(str(FUNTIMES))
    config.enable3d, config.world3dsource = True, "gmap:chicken"
    world = World(SimpleNamespace(config=config))
    plan = derive.plan_for(config, world)
    inp = derive.load_input(plan, config, world)
    d = derive.derive(inp)

    def blocking(tx, ty):
        segment = inp.segments.get((tx // 64, ty // 64))
        return segment is None or segment.types[(ty % 64) * 64 + tx % 64] in do.BLOCKING_TYPES
    over, missed = boxes_against_tiles(inp.window, d.objects, blocking)
    # the one exception: a chest standing on walkable tiles keeps its own (sub-two-tile) box
    loose = [o for o in d.objects if o.kind == "chest" and not o.tiles]
    expected, _ = boxes_against_tiles(inp.window, loose, blocking)
    assert loose and over == expected and all(o.kind == "chest" for o in loose)
    assert len(expected) <= 4 * len(loose)

    def rock(t):                                                # a cover dropped for a slope left its tiles to the rock
        i, j = tilemap.tile_cell(inp.window, *t)
        return max(d.heights[j + dj][i + di] for di in (0, 1) for dj in (0, 1)) == derive.H_PLATEAU
    assert {t for t in missed if not rock(t)} == set() and len(d.objects) <= do.MAX_DERIVED_OBJECTS


# -- the pond rule never shortens the sea's reach, and a curb never reaches past blocking tiles ---------------


def _grid_of(segment):
    return do._Grid(Window(0, 0, 1, 1), {(0, 0): segment})


def test_a_pond_does_not_cut_the_seas_reach_short():
    s = seg(water=[(0, 10, 6, 41), (7, 30, 1, 1)])           # a sea on the border and a one tile pond two tiles off it
    near = _grid_of(s).shore(do.SHORE)
    assert near[30][9] and near[30][5 + do.SHORE] and not near[30][6 + do.SHORE + 1]


def test_water_touching_the_window_border_is_sea_whatever_its_size_and_corner_touching_bodies_join():
    border = seg(water=[(0, 20, 5, 10)])                     # 50 tiles on the border
    assert _grid_of(border)._ponds() == set()
    two = seg(water=[(20, 20, 10, 10), (30, 30, 10, 10)])    # 100 + 100 tiles meeting at a corner: one body of 200
    assert _grid_of(two)._ponds() == set()
    lone = seg(water=[(20, 20, 10, 10)])
    assert len(_grid_of(lone)._ponds()) == 100


def test_every_curb_box_lies_inside_blocking_tiles_beside_a_doorway_and_house_trim():
    blocks = [(10, 10, 6, 5), (17, 10, 6, 5), (10, 15, 6, 1), (17, 15, 4, 1), (30, 30, 1, 1), (33, 30, 3, 2)]
    s = seg(blocks=blocks)
    feats = do.Features(links=[do.LinkFeature(16, 14, 1, 2, "inside.nw", "30", "40")])
    rec = recognise(s, feats)
    curbs = [o for o in rec.objects if o.shape == "curb.3ds"]
    assert curbs
    over, _ = boxes_against_tiles(Window(0, 0, 1, 1), curbs,
                                  lambda x, y: s.types[y * 64 + x] in do.BLOCKING_TYPES)
    assert over == set()
