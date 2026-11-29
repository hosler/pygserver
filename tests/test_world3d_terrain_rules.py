"""Material assignment, flattening and ground placement in the world file (our 3D extension)."""
import json
import os

import pytest

pytest.importorskip("reborn_protocol.link3d")

from pygserver.world3d.config3d import World3DError, ground_height, parse_world3d  # noqa: E402

BASE = {"spawn": [0, 0, 1]}


def world(terrain, **rest):
    w = dict(BASE, terrain=terrain, **rest)
    return parse_world3d(json.dumps(w))


def hills(**extra):
    t = {"generator": {"type": "hills", "seed": 3, "base": 10, "amplitude": 30, "wavelength": 16},
         "squaresize": 4, "materials": ["grass", "sand", "rock", "dirt"]}
    t.update(extra)
    return t


def mats(d):
    return d.scene.terrain.materials


def test_height_and_slope_rules_pick_materials_and_the_first_match_wins():
    d = world(hills(generator={"type": "hills", "seed": 3, "base": 10, "amplitude": 50, "wavelength": 8},
                    assign={"default": "grass", "rules": [
        {"material": "sand", "maxheight": 0}, {"material": "rock", "minslope": 0.3},
        {"material": "dirt", "minheight": 25}]}))
    h, m = d.scene.terrain.heights, mats(d)
    ids = {0, 1, 2, 3}
    assert {v for row in m for v in row} <= ids and len({v for row in m for v in row}) >= 3
    for j in range(1, 255, 5):
        for i in range(1, 255, 5):
            if h[j][i] <= 0:
                assert m[j][i] == 1                       # the first rule, even where it is steep too
            dx = (h[j][i + 1] - h[j][i - 1]) / 8
            dy = (h[j + 1][i] - h[j - 1][i]) / 8
            if h[j][i] > 0 and (dx * dx + dy * dy) ** 0.5 >= 0.3:
                assert m[j][i] == 2
            if h[j][i] > 25 and (dx * dx + dy * dy) ** 0.5 < 0.3:
                assert m[j][i] == 3


def test_default_and_noise_are_deterministic_and_seeded():
    spec = hills(assign={"default": "sand", "seed": 5,
                         "rules": [{"material": "dirt", "noise": {"scale": 20, "min": 0.5}}]})
    a, b = mats(world(spec)), mats(world(spec))
    assert a == b
    flat = {v for row in a for v in row}
    assert flat == {1, 3}
    spec["assign"]["seed"] = 6
    assert mats(world(spec)) != a


def test_a_path_paints_a_ribbon_and_comes_last():
    d = world(hills(assign={"default": "grass", "rules": [{"material": "sand", "minheight": -999}],
                            "paths": [{"material": "dirt", "width": 8, "points": [[0, -100], [0, 100]]}]}))
    m = mats(d)
    for j in range(128 - 20, 128 + 20):
        assert m[j][128] == 3 and m[j][127] == 3          # the centre line and a square beside it
        assert m[j][140] == 1                             # far from the path: the rule below it
    assert m[128][128 + 6] == 1


def test_a_single_point_path_is_a_disc_and_a_bad_one_is_refused():
    d = world(hills(assign={"paths": [{"material": "rock", "width": 12, "points": [[40, 40]]}]}))
    assert mats(d)[128 + 10][128 + 10] == 2 and mats(d)[128 - 30][128] == 0
    for bad in ({"material": "rock", "width": 12, "points": []},
                {"material": "nope", "width": 12, "points": [[0, 0]]},
                {"material": "rock", "width": 0, "points": [[0, 0]]},
                {"material": "rock", "width": 4, "points": [[0, 99999]]},
                {"material": "rock", "width": 4, "points": [[0, 0]] * 300}):
        with pytest.raises(World3DError):
            world(hills(assign={"paths": [bad]}))


@pytest.mark.parametrize("assign", [
    {"default": "lava"}, {"rules": [{"material": "nope"}]}, {"rules": [{"material": "sand", "minslope": -1}]},
    {"rules": [{"material": "sand", "noise": {"scale": 0}}]}, {"rules": [{"material": "sand", "bogus": 1}]},
    {"rules": [{"material": "sand"}] * 65}, {"unknown": 1}, {"seed": -1}, [],
])
def test_bad_assignments_are_refused(assign):
    with pytest.raises(World3DError):
        world(hills(assign=assign))


def test_assign_and_materialmap_exclude_each_other_and_a_heightmap_can_be_assigned():
    grid = [[float(i % 7) for i in range(256)] for _ in range(256)]
    both = {"heightmap": grid, "squaresize": 4, "materials": ["a", "b"], "materialmap": [[0] * 256] * 256,
            "assign": {"rules": [{"material": "b", "minheight": 3}]}}
    with pytest.raises(World3DError):
        world(both)
    both.pop("materialmap")
    m = mats(world(both))
    assert m[10][3] == 1 and m[10][1] == 0


def test_a_generated_terrain_without_assign_keeps_its_height_bands():
    d = world(hills())
    ids = {v for row in mats(d) for v in row}
    assert ids == {0, 1, 2, 3}


def test_flatten_levels_a_clearing_and_blends_out():
    plain = world(hills())
    d = world(hills(flatten=[{"center": [0, 0], "radius": 40, "falloff": 40, "height": 22}]))
    h = d.scene.terrain.heights
    for x, y in ((0, 0), (20, 20), (-30, 10), (39, 0)):
        assert abs(ground_height(h, 4, x, y) - 22) < 1e-6
    far = (500, 500)
    assert ground_height(h, 4, *far) == ground_height(plain.scene.terrain.heights, 4, *far)
    mid = ground_height(h, 4, 60, 0)
    orig = ground_height(plain.scene.terrain.heights, 4, 60, 0)
    assert min(orig, 22) <= mid <= max(orig, 22)
    # without a height it takes the ground height at its centre
    c = world(hills(flatten=[{"center": [100, 100], "radius": 10, "falloff": 0}]))
    assert abs(ground_height(c.scene.terrain.heights, 4, 100, 100)
               - ground_height(plain.scene.terrain.heights, 4, 100, 100)) < 1e-6


@pytest.mark.parametrize("flatten", [
    [{"center": [0, 0]}], [{"center": [0, 0], "radius": -1}], [{"center": [9999, 0], "radius": 5}],
    [{"center": [0, 0], "radius": 5, "height": 99999}], "x", [{"center": [0, 0], "radius": 5}] * 65,
    [{"center": [0, 0], "radius": 5, "colour": 1}],
])
def test_bad_flatten_entries_are_refused(flatten):
    with pytest.raises(World3DError):
        world(hills(flatten=flatten))


def test_the_work_budget_stops_absurd_terrain_rules():
    wide = [{"center": [0, 0], "radius": 1000, "falloff": 1000}] * 64
    with pytest.raises(World3DError, match="expensive"):
        world(hills(flatten=wide))
    paths = [{"material": "dirt", "width": 256, "points": [[-500, -500], [500, 500]] * 120}] * 20
    with pytest.raises(World3DError, match="expensive"):
        world(hills(assign={"paths": paths}))


def test_objects_and_spawn_can_sit_on_the_ground():
    spec = hills()
    objs = [{"name": "A", "position": [40, 12, 0], "ground": True},
            {"name": "B", "position": [40, 12, 2.5], "ground": True},
            {"name": "C", "position": [40, 12, 7]}]
    d = world(spec, objects=objs, groundspawn=True)
    g = ground_height(d.scene.terrain.heights, 4, 40, 12)
    a, b, c = d.scene.objects
    assert a.position[2] == pytest.approx(g) and b.position[2] == pytest.approx(g + 2.5) and c.position[2] == 7
    d2 = parse_world3d(json.dumps(dict(BASE, terrain=spec, groundspawn=True)))
    assert d2.scene.spawn[2] == pytest.approx(ground_height(d2.scene.terrain.heights, 4, 0, 0) + 1)


def test_ground_needs_a_terrain_and_a_boolean():
    with pytest.raises(World3DError):
        parse_world3d(json.dumps({"spawn": [0, 0, 1], "objects": [{"name": "A", "position": [0, 0, 0],
                                                                   "ground": True}]}))
    with pytest.raises(World3DError):
        parse_world3d(json.dumps({"spawn": [0, 0, 1], "groundspawn": True}))
    with pytest.raises(World3DError):
        world(hills(), objects=[{"name": "A", "position": [0, 0, 0], "ground": 1}])


def test_ground_height_is_bilinear_and_clamps_at_the_edge():
    h = [[float(x + 2 * y) for x in range(256)] for y in range(256)]
    assert ground_height(h, 4, 0.0, 0.0) == pytest.approx(128 + 256)
    assert ground_height(h, 4, 2.0, 0.0) == pytest.approx(128 + 256 + 0.5)
    assert ground_height(h, 4, 1e6, 1e6) == pytest.approx(255 + 510)


def test_the_example_world_uses_its_features_and_names_only_generated_files():
    from pygserver.world3d.config3d import load_world3d
    from .test_world3d_assets import assets
    root = os.path.join(os.path.dirname(__file__), "..")
    d = load_world3d(os.path.join(root, "config", "world3d.json"))
    sc = d.scene
    assert sc.player_shape == "figure.3ds" and len(sc.objects) >= 12
    served = {n for n in assets()}
    for o in sc.objects:
        assert o.shape in served, o.name
    for tex in list(sc.terrain.material_names) + sc.sky.textures.split(","):
        assert tex + ".png" in served, tex
    used = {v for row in sc.terrain.materials for v in row}
    assert used == set(range(len(sc.terrain.material_names)))       # every listed material appears
    assert sc.terrain.material_names[0] == "grass"                    # the real client paints near ground with it
    ground = ground_height(sc.terrain.heights, sc.terrain.square_size, sc.spawn[0], sc.spawn[1])
    assert 0.5 <= sc.spawn[2] - ground <= 3


def _noise_rule(i, material="sand"):
    return {"material": material, "noise": {"scale": 5.0 + i, "min": 0.4, "max": 0.6}}


def test_many_distinct_noise_rules_are_refused_before_the_slow_loop():
    import time
    rules = [_noise_rule(i) for i in range(64)]
    start = time.monotonic()
    with pytest.raises(World3DError, match="expensive"):
        world(hills(assign={"rules": rules}))
    assert time.monotonic() - start < 1.0


def test_repeated_noise_fields_are_evaluated_once_per_square():
    import time
    rules = [dict(_noise_rule(0), minheight=-1000.0 + i) for i in range(16)]
    start = time.monotonic()
    world(hills(assign={"rules": rules}))
    assert time.monotonic() - start < 1.0


def test_the_example_world_loads_in_under_a_second():
    import time
    from pygserver.world3d.config3d import load_world3d
    root = os.path.join(os.path.dirname(__file__), "..")
    start = time.monotonic()
    load_world3d(os.path.join(root, "config", "world3d.json"))
    assert time.monotonic() - start < 1.0
