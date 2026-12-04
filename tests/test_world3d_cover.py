"""Grass ground cover of a derived world (world3d/derive_cover.py): replicator boxes on walkable grass,
the option, the cache, the world file keys and the order the ghosts go out in."""
import json
import random

import pytest

link3d = pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import GhostCreated  # noqa: E402
from reborn_protocol.link3d.scene import MAX_REPLICATORS, validate_replicator, validate_scene  # noqa: E402

from pygserver.config import ServerConfig  # noqa: E402
from pygserver.world3d import derive, derive_cache, derive_cover  # noqa: E402
from pygserver.world3d.config3d import World3DError, parse_world3d  # noqa: E402
from pygserver.world3d.derive import GRASS, GROUND  # noqa: E402

from .test_world3d import A1, Pump, make_world as make_link_world  # noqa: E402
from .test_world3d_derive import build, flat, make_world, segment  # noqa: E402

N = derive.GRID_SQUARES
KIND = derive_cover.KIND


def mixed():
    """A flat window of one segment with a pond and a blocking patch (house-like) in it."""
    def fn(x, y):
        if 10 <= x < 20 and 10 <= y < 20:
            return 11                    # a pond
        if 40 <= x < 52 and 30 <= y < 41:
            return 22                    # a blocking patch (house-like)
        return 0
    return build({(0, 0): segment(fn)})


def tiles_of_cells(entry):
    """The tiles (column i, row j of the 3D grid) the box admits cells for: each cell owns the 8 m square
    round its corner, corners at multiples of 8 inside [x0, x1) x [y0, y1)."""
    x0, y0, x1, y1 = entry["box"]
    out = []
    for cy in range(-(-y0 // 8), -(-y1 // 8)):
        for cx in range(-(-x0 // 8), -(-x1 // 8)):
            for j in range(128 + cy * 8 - 4, 128 + cy * 8 + 4):
                for i in range(128 + cx * 8 - 4, 128 + cx * 8 + 4):
                    out.append((i, j))
    return out


#: Written out on purpose (a test must not restate the constant it checks): 60 % of a cell's 64 tiles, rounded up.
NEED = 39


def cells_of(entry):
    """The cells (lists of 64 tiles) a box admits."""
    tiles = tiles_of_cells(entry)
    return [tiles[k:k + 64] for k in range(0, len(tiles), 64)]


def test_every_cell_a_box_admits_is_mostly_walkable_grass_and_boxes_are_disjoint():
    d = mixed()
    entries = derive_cover.world_entries(d.cover)
    assert entries, "a meadow with a pond and a blocking patch must still have grass cover"
    seen = set()
    for e in entries:
        for cell in cells_of(e):
            usable = 0
            for i, j in cell:
                assert 0 <= i < N and 0 <= j < N
                assert (i, j) not in seen                      # the boxes are disjoint
                seen.add((i, j))
                usable += d.classes[j][i] == GROUND and d.materials[j][i] == GRASS
            assert usable >= NEED, (e["name"], usable)
    assert len(seen) == d.cover.covered_tiles
    assert 0 < d.cover.covered_grass <= d.cover.grass_tiles


def test_the_pond_and_the_blocking_patch_cost_a_cell_at_most_its_unusable_share():
    d = mixed()
    for e in derive_cover.world_entries(d.cover):
        for cell in cells_of(e):
            water = sum(d.classes[j][i] == derive.WATER for i, j in cell)
            block = sum(d.classes[j][i] == derive.BLOCK for i, j in cell)
            assert water + block <= 64 - NEED


def test_the_box_is_in_3d_metres_with_the_north_up_row_order():
    # grass only in the northmost rows of the segment: its boxes must lie at positive 3D y
    d = build({(0, 0): segment(lambda x, y: 0 if y < 24 else 22)})
    entries = derive_cover.world_entries(d.cover)
    assert entries
    for e in entries:
        assert e["box"][1] >= 0 and e["box"][3] > 0, e["box"]
    # and a mirror image lies at negative y
    d = build({(0, 0): segment(lambda x, y: 0 if y >= 40 else 22)})
    for e in derive_cover.world_entries(d.cover):
        assert e["box"][3] <= 1 and e["box"][1] < 0, e["box"]


def test_random_masks_give_disjoint_rectangles_of_cells_with_enough_grass_within_the_cap():
    rng = random.Random(9)
    for _ in range(12):
        density = rng.choice([0.3, 0.6, 0.9, 0.98])
        ok = [[rng.random() < density for _ in range(N)] for _ in range(N)]
        for _ in range(6):                                 # whole blocks too, so rectangles can grow
            i0, j0 = rng.randrange(0, 200), rng.randrange(0, 200)
            for j in range(j0, j0 + rng.randrange(8, 50)):
                for i in range(i0, i0 + rng.randrange(8, 50)):
                    if j < N and i < N:
                        ok[j][i] = True
        cover = derive_cover.plan(ok)
        assert len(cover.rects) <= derive_cover.MAX_COVER <= MAX_REPLICATORS
        seen = set()
        for e in derive_cover.world_entries(cover):
            for cell in cells_of(e):
                assert sum(ok[j][i] for i, j in cell) >= NEED
                for i, j in cell:
                    assert 0 <= i < N and 0 <= j < N and (i, j) not in seen
                    seen.add((i, j))
        assert cover.covered_tiles == len(seen)
        assert cover.covered_cells + cover.dropped_for_cap == cover.usable_cells


def cell_mask(grass_tiles, bare_tiles=0):
    """Masks with one 8 x 8 cell (column 10, row 10: tiles 76..83) holding that many grass and bare tiles,
    filled in row order, the bare ones after the grass."""
    ok = [[False] * N for _ in range(N)]
    bare = [[False] * N for _ in range(N)]
    tiles = [(76 + k % 8, 76 + k // 8) for k in range(64)]
    for i, j in tiles[:grass_tiles]:
        ok[j][i] = True
    for i, j in tiles[grass_tiles:grass_tiles + bare_tiles]:
        bare[j][i] = True
    return ok, bare


def test_a_cell_with_39_grass_tiles_is_used_and_one_with_38_is_left_out():
    assert derive_cover.MIN_CELL_GRASS == 0.6
    used = derive_cover.plan(cell_mask(39)[0])
    assert used.usable_cells == 1 and used.rects == [(10, 10, 10, 10)]
    left_out = derive_cover.plan(cell_mask(38)[0])
    assert left_out.usable_cells == 0 and left_out.rects == []


def test_a_cell_holding_more_than_the_allowed_sand_or_swamp_is_left_out():
    assert derive_cover.MAX_CELL_BARE == 4
    ok, bare = cell_mask(50, 4)
    assert derive_cover.plan(ok, bare=bare).rects == [(10, 10, 10, 10)]
    ok, bare = cell_mask(50, 5)
    assert derive_cover.plan(ok, bare=bare).rects == []
    assert derive_cover.plan(ok).rects == [(10, 10, 10, 10)]          # no bare mask: grass alone decides
    assert derive_cover.plan(ok, bare=bare, max_bare=5).rects == [(10, 10, 10, 10)]


def test_derived_cover_keeps_cells_with_sand_off_the_boxes():
    d = mixed()                                           # the pond's shore is sand
    sandy = {(i, j) for j in range(N) for i in range(N)
             if d.classes[j][i] == GROUND and d.materials[j][i] == derive.SAND}
    assert sandy
    assert derive_cover.world_entries(d.cover)
    for e in derive_cover.world_entries(d.cover):
        for cell in cells_of(e):
            assert len([t for t in cell if t in sandy]) <= derive_cover.MAX_CELL_BARE


def test_the_cap_keeps_the_largest_rectangles_and_counts_the_cells_left_bare():
    ok = [[False] * N for _ in range(N)]
    # 35 isolated usable cells (cells start at tile 4 + 8k; every other cell used): more than the cap
    for r in range(7):
        for c in range(5):
            j0, i0 = 4 + r * 32, 4 + c * 32
            for j in range(j0, j0 + 8):
                for i in range(i0, i0 + 8):
                    ok[j][i] = True
    for j in range(4, 12):                                 # widen the first row of cells: a larger rectangle
        for i in range(4, 4 + 8 * 6):
            ok[j][i] = True
    cover = derive_cover.plan(ok)
    assert len(cover.rects) == derive_cover.MAX_COVER
    assert cover.dropped_for_cap > 0
    sizes = [(c1 - c0 + 1) * (r1 - r0 + 1) for c0, r0, c1, r1 in cover.rects]
    assert sizes == sorted(sizes, reverse=True)            # largest first
    assert cover.covered_cells + cover.dropped_for_cap == cover.usable_cells


def test_the_plan_is_deterministic():
    a, b = mixed(), mixed()
    assert derive_cover.world_entries(a.cover) == derive_cover.world_entries(b.cover)
    assert derive.world_text(a) == derive.world_text(b)


def test_every_spec_validates_and_the_wire_numbers_are_in_range():
    d = mixed()
    text = derive.world_text(d)
    definition = parse_world3d(text)
    validate_scene(definition.scene)
    assert definition.scene.replicators
    cells = (2 * derive_cover.RADIUS + 1) ** 2
    assert cells * derive_cover.COUNT_MAX <= 8100 <= 20000    # worst case in reach, under the client instance total of 20000
    for k in definition.scene.replicators:
        validate_replicator(k)
        assert k.kind == KIND and k.shape_files == derive_cover.TEXTURE
        assert k.radius == derive_cover.RADIUS and (k.min_objects, k.max_objects) == (derive_cover.COUNT_MIN, derive_cover.COUNT_MAX)
        assert k.allow_terrain and not (k.allow_interiors or k.allow_statics or k.allow_water or k.allow_water_surface)
        assert k.surface_type == -1 and not k.hide
        assert k.box_min[2] == derive_cover.Z_MIN and k.box_max[2] == derive_cover.Z_MAX
    assert len({k.seed for k in definition.scene.replicators}) == len(definition.scene.replicators)


def test_grass_off_gives_the_scene_of_version_six_byte_for_byte():
    segs = {(0, 0): segment(lambda x, y: 11 if 10 <= x < 20 and 10 <= y < 20 else 0)}
    with_grass = build(segs)
    without = build(segs, grass=False)
    assert without.cover is None
    assert "replicators" not in derive.to_world_dict(without)
    shared = derive.to_world_dict(with_grass)
    assert "replicators" in shared
    del shared["replicators"]
    assert json.dumps(shared, separators=(",", ":"), sort_keys=True) == derive.world_text(without)
    assert not parse_world3d(derive.world_text(without)).scene.replicators


def test_the_option_reads_defaults_on_and_round_trips(tmp_path):
    assert ServerConfig().world3dgrass is True
    (tmp_path / "config").mkdir()
    opts = tmp_path / "config" / "serveroptions.txt"
    opts.write_text("enable3d = true\nworld3dsource = gmap:m\nworld3dgrass = false\n")
    config = ServerConfig.from_server_dir(str(tmp_path))
    assert config.world3dgrass is False
    opts.write_text("enable3d = true\nworld3dsource = gmap:m\n")
    assert ServerConfig.from_server_dir(str(tmp_path)).world3dgrass is True


@pytest.mark.parametrize("word,expected", [("false", False), ("FALSE", False), ("0", False), ("no", False),
                                           ("off", False), ("true", True), ("1", True), ("yes", True)])
def test_the_grass_option_takes_the_usual_false_spellings(tmp_path, word, expected):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "serveroptions.txt").write_text("world3dgrass = %s\n" % word)
    assert ServerConfig.from_server_dir(str(tmp_path)).world3dgrass is expected


def test_the_option_reaches_the_derive_and_the_cache_carries_the_replicators(tmp_path):
    config, world, _ = make_world(tmp_path)
    first = derive_cache.load_derived(config, world)
    assert not first.cache_hit and first.definition.scene.replicators
    second = derive_cache.load_derived(config, world)
    assert second.cache_hit
    got = [(k.name, k.box_min, k.box_max, k.seed, k.shape_files) for k in second.definition.scene.replicators]
    want = [(k.name, k.box_min, k.box_max, k.seed, k.shape_files) for k in first.definition.scene.replicators]
    assert got == want and got
    config.world3dgrass = False                            # another key: derived again, none sent
    third = derive_cache.load_derived(config, world)
    assert not third.cache_hit and not third.definition.scene.replicators
    assert derive_cache.load_derived(config, world).cache_hit
    config.world3dgrass = True
    assert derive_cache.load_derived(config, world).cache_hit      # the first file is still there


def test_the_derive_version_was_bumped():
    assert derive.DERIVE_VERSION >= 7


# -- the world file key ------------------------------------------------------------------------------


def world_json(replicators):
    return json.dumps({"spawn": [0, 0, 1], "replicators": replicators})


def test_a_hand_written_world_can_carry_replicators():
    w = parse_world3d(world_json([{"name": "Meadow", "box": [-64, -64, 64, 64], "shapes": "tuft.png"}]))
    (k,) = w.scene.replicators
    assert (k.kind, k.radius, k.box_min, k.box_max) == (KIND, 5, (-64, -64, -32767), (64, 64, 32767))
    assert (k.min_objects, k.max_objects, k.allowed_slope) == (9, 12, 30)


@pytest.mark.parametrize("bad", [
    {"name": "A", "box": [0, 0, 8], "shapes": "t.png"},
    {"name": "A", "box": [8, 0, 0, 8], "shapes": "t.png"},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "../t.png"},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "t.png", "kind": "GameObject"},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "t.png", "radius": 0},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "t.png", "count": [5, 2]},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "t.png", "count": [1, 101]},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "t.png", "count": [1.5, 3]},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "t.png", "slope": 91},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "t.png", "z": [5, -5]},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "t.png", "z": [3, 3]},
    {"name": "A", "box": [0, 0, 8, 8], "shapes": "t.png", "extra": 1},
    {"name": "", "box": [0, 0, 8, 8], "shapes": "t.png"},
])
def test_a_bad_replicator_entry_is_refused(bad):
    with pytest.raises(World3DError):
        parse_world3d(world_json([bad]))


def test_replicators_are_capped_and_names_are_unique():
    many = [{"name": "R%d" % i, "box": [0, 0, 8, 8], "shapes": "t.png"} for i in range(MAX_REPLICATORS + 1)]
    with pytest.raises(World3DError):
        parse_world3d(world_json(many))
    with pytest.raises(World3DError):
        parse_world3d(world_json(many[:2] + [dict(many[0])]))


# -- the order on the link ------------------------------------------------------------------------------


async def test_replicators_go_out_after_every_scene_object_and_arrive():
    objects = [{"name": "O%02d" % i, "position": [i * 4 - 60, 3, 1], "shape": "crate.3ds"} for i in range(30)]
    d = parse_world3d(json.dumps({
        "sun": {}, "sky": {}, "objects": objects, "spawn": [0, 0, 1],
        "replicators": [{"name": "G%d" % i, "box": [i * 16, 0, i * 16 + 9, 9], "shapes": "tuft.png"}
                        for i in range(4)]}))
    clock, server, world, ep, tr = make_link_world(d)
    pump = Pump(clock, ep, tr)
    server.login(world, 1, "alice")
    pump.add(A1, "alice")

    def created():
        return [e for e in pump.events[A1] if isinstance(e, GhostCreated)]

    def n_cover():
        return sum(1 for e in created() if e.class_name == KIND)
    await pump.run(30, until=lambda: n_cover() == 4)
    names = [(e.class_name, getattr(e.state, "name", "")) for e in created()]
    kinds = [c for c, _ in names]
    assert kinds.count(KIND) == 4
    first_cover = kinds.index(KIND)
    objs_before = [n for c, n in names[:first_cover] if c == "GameObject" and n.startswith("O")]
    assert len(objs_before) == 30, "every scene object is ghosted before the first replicator"
    assert all(c == KIND for c in kinds[first_cover:])
    got = [e.state for e in created() if e.class_name == KIND]
    assert [s.shape_files for s in got] == ["tuft.png"] * 4
    assert got[0].radius == 5 and (got[0].box_min[0], got[0].box_max[0]) == (0, 9)


async def test_a_world_without_replicators_sends_none():
    d = parse_world3d(json.dumps({"sun": {}, "sky": {}, "spawn": [0, 0, 1],
                                  "objects": [{"name": "O1", "position": [3, 3, 1], "shape": "crate.3ds"}]}))
    clock, server, world, ep, tr = make_link_world(d)
    pump = Pump(clock, ep, tr)
    server.login(world, 1, "alice")
    pump.add(A1, "alice")
    await pump.run(3)
    assert not [e for e in pump.events[A1] if isinstance(e, GhostCreated) and "Replicator" in e.class_name]
