"""The `water` list of world3d.json, the pond in the example village, its generated texture, and what
`tools validate` reports for water and weapons3d."""
import copy
import json
from pathlib import Path

import pytest

pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d.scene import MAX_WATERS, validate_scene  # noqa: E402

from pygserver.world3d import tools  # noqa: E402
from pygserver.world3d.config3d import World3DError, load_world3d, parse_world3d  # noqa: E402

from .test_world3d import FLAT_WORLD  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
POND = {"name": "Pond", "center": [10, 20], "size": [30, 24], "surface": 2.5, "depth": 4}


def world(*waters, **extra):
    return parse_world3d(json.dumps(dict(FLAT_WORLD, water=list(waters), **extra)))


def test_a_minimal_pond_maps_onto_a_water_spec():
    d = world(POND)
    (k,) = d.scene.waters
    assert k.name == "Pond" and k.position == (-5.0, 8.0, -1.5) and k.extent == (30.0, 24.0, 4.0)
    assert k.surface_height == 2.5 and k.textures == ("",) * 5 and k.key == ("water", 0)
    validate_scene(d.scene)


def test_every_option_is_carried_over():
    full = dict(POND, textures=["water", "mask"], submerge=["under"], liquidtype=2, opacity=0.4, wavemagnitude=0.1,
                density=2, viscosity=3, envintensity=0.2, specularpower=9, specular=[1, 2, 3, 4], ignoreterrain=True)
    (k,) = world(full).scene.waters
    assert k.textures == ("water", "mask", "", "", "") and k.submerge_textures == ("under", "")
    assert (k.liquid_type, k.opacity, k.wave_magnitude, k.density, k.viscosity, k.env_map_intensity,
            k.specular_power, k.specular_color, k.ignore_terrain) == (2, 0.4, 0.1, 2.0, 3.0, 0.2, 9.0, (1, 2, 3, 4), True)


def test_no_water_key_means_no_water():
    assert parse_world3d(json.dumps(FLAT_WORLD)).scene.waters == []


@pytest.mark.parametrize("mutate, message", [
    (lambda p: p.update(extra=1), "unknown"),
    (lambda p: p.pop("surface"), "needs"),
    (lambda p: p.update(name=""), "name"),
    (lambda p: p.update(name="a b"), "name"),
    (lambda p: p.update(center=[0]), "center"),
    (lambda p: p.update(center=[0, float("nan")]), "number"),
    (lambda p: p.update(center=[0, True]), "number"),
    (lambda p: p.update(size=[0, 5]), "size"),
    (lambda p: p.update(size=[5, 1e9]), "size"),
    (lambda p: p.update(size=[5, -1]), "size"),
    (lambda p: p.update(surface=1e9), "surface"),
    (lambda p: p.update(surface="1"), "surface"),
    (lambda p: p.update(depth=0), "depth"),
    (lambda p: p.update(depth=1e6), "depth"),
    (lambda p: p.update(textures=["a"] * 6), "textures"),
    (lambda p: p.update(textures=["a/b"]), "bare"),
    (lambda p: p.update(textures=[""]), "bare"),
    (lambda p: p.update(textures="water"), "textures"),
    (lambda p: p.update(submerge=["a", "b", "c"]), "submerge"),
    (lambda p: p.update(liquidtype=256), "liquidtype"),
    (lambda p: p.update(liquidtype=1.5), "liquidtype"),
    (lambda p: p.update(opacity=float("inf")), "number"),
    (lambda p: p.update(opacity=1e9), "opacity"),
    (lambda p: p.update(specular=[1, 2, 3]), "specular"),
    (lambda p: p.update(specular=[1, 2, 3, 300]), "specular"),
    (lambda p: p.update(ignoreterrain=1), "true or false"),
])
def test_hostile_water_entries_are_refused(mutate, message):
    p = copy.deepcopy(POND)
    mutate(p)
    text = json.dumps(dict(FLAT_WORLD, water=[p]), allow_nan=True)
    with pytest.raises(World3DError, match=message):
        parse_world3d(text)


def test_water_list_limits():
    with pytest.raises(World3DError, match="at most"):
        world(*[dict(POND, name="p%d" % i) for i in range(MAX_WATERS + 1)])
    with pytest.raises(World3DError, match="unique"):
        world(POND, dict(POND, name="pond"))
    with pytest.raises(World3DError, match="list"):
        parse_world3d(json.dumps(dict(FLAT_WORLD, water=5)))


TERRAIN = {"generator": {"type": "hills", "seed": 3, "base": 5, "amplitude": 4}, "squaresize": 4, "materials": ["grass"]}


def test_a_block_must_overlap_the_terrain_and_sit_in_the_height_band():
    base = dict(FLAT_WORLD, terrain=TERRAIN, spawn=[0, 0, 10])
    ok = dict(POND, center=[512, 0], size=[40, 40], surface=5)        # half over the edge (half extent 512)
    parse_world3d(json.dumps(dict(base, water=[ok])))
    with pytest.raises(World3DError, match="outside the terrain"):
        parse_world3d(json.dumps(dict(base, water=[dict(ok, center=[540, 0])])))
    with pytest.raises(World3DError, match="surface"):
        parse_world3d(json.dumps(dict(base, water=[dict(ok, surface=4000)])))


def test_the_example_village_has_a_pond_in_the_sand_basin():
    d = load_world3d(ROOT / "config" / "world3d.json")
    (k,) = d.scene.waters
    t = d.scene.terrain
    assert k.name == "Pond" and k.textures[0] == "water"
    # the middle of the pond sits on sand below the surface; the block bottom is under the ground
    cx, cy = k.position[0] + k.extent[0] / 2, k.position[1] + k.extent[1] / 2
    i, j = int(cx / t.square_size) + 128, int(cy / t.square_size) + 128
    assert t.materials[j][i] == 1                                   # "sand", the second material
    assert t.heights[j][i] < k.surface_height < t.heights[j][i] + 6
    assert k.position[2] < t.heights[j][i]
    assert (ROOT / "assets3d" / "water.png").is_file()


def test_validate_reports_water_and_checks_weapons3d(tmp_path, capsys):
    (tmp_path / "config").mkdir()
    (tmp_path / "weapons").mkdir()
    (tmp_path / "assets3d").mkdir()
    w = dict(FLAT_WORLD, water=[dict(POND, textures=["water"])], weapons3d=["Present", "Absent"])
    (tmp_path / "config" / "world3d.json").write_text(json.dumps(w))
    (tmp_path / "weapons" / "weaponPresent.txt").write_text("GRAWP001\nREALNAME present\nIMAGE\nSCRIPT\nSCRIPTEND\n")
    code = tools.main(["validate", str(tmp_path / "config" / "world3d.json"), "--strict"])
    out = capsys.readouterr().out
    assert code == 2
    assert "water: Pond, 30 x 24 m at (-5.0, 8.0), surface 2.5 m, depth 4 m, textures water" in out
    assert "weapons3d: Present, Absent" in out
    assert "MISSING texture water (water \"Pond\")" in out
    assert "MISSING weapon Absent" in out and "MISSING weapon Present" not in out


def test_validate_of_the_example_world_passes_strict(capsys):
    assert tools.main(["validate", str(ROOT / "config" / "world3d.json"), "--strict"]) == 0
    out = capsys.readouterr().out
    assert "water: Pond" in out and "weapons3d: DayNight3D, GuiDemo3D" in out and "MISSING" not in out


async def test_the_water_block_reaches_a_linked_client():
    from .test_world3d import A1, Pump, _ready, make_world
    clock, server, w3d, ep, tr = make_world(world(dict(POND, textures=["water"])))
    pump = Pump(clock, ep, tr)
    server.login(w3d, 2, "alice")
    c = pump.add(A1, "alice")
    await pump.run(30, until=lambda: _ready(pump, A1))
    assert _ready(pump, A1)
    blocks = [g for _, g in c.ghosts.items() if g.class_name == "WaterBlock"]
    assert len(blocks) == 1 and blocks[0].state.name == "Pond" and blocks[0].state.textures[0] == "water"
    assert blocks[0].state.scale == (30.0, 24.0, 4.0)
