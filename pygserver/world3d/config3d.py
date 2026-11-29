"""The 3D world definition: ``world3d.json`` read, checked and mapped onto ``link3d.scene``.

pygserver's own format (the reference server has no 3D side). One JSON object::

    {
      "terrain": {
        "generator": {"type": "hills", "seed": 7, "base": 20, "amplitude": 12, "wavelength": 40},
          or "heightmap": [[h, ...] x 256] x 256, metres, with an optional
             "materialmap": [[id, ...] x 256] x 256 (ids index "materials")
        "squaresize": 8,               1..64 metres per square
        "materials": ["grass", ...],   1..31 texture names, written to heights.info
        "repeat": false,               optional
        "name": "Terrain"              optional
      },
      "sun": {"direction": [x, y, z], "color": [r, g, b, a], "ambient": [r, g, b, a]},
      "sky": {"textures": [six names], "visibledistance": 500, "fogcolor": [r, g, b],
              "solidcolor": [r, g, b]},
      "objects": [{"name": "Crate", "shape": "", "skin": "", "position": [x, y, z],
                   "rotation": [ax, ay, az, angle], "scale": [x, y, z]}],
      "spawn": [x, y, z],
      "camera": [dx, dy, dz],          optional offset of the follow camera
      "playershape": ""                optional shape of every player's object
    }

Everything is strict: an unknown key, a wrong type, a non-finite or out-of-range number, a
grid of the wrong size or a name that is not a bare file name raises :class:`World3DError`
before anything is built. The terrain is compiled (256 settled chunks) at load.
"""
from __future__ import annotations

import json
import math
import os
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from reborn_protocol.link3d.limits import (MAX_NAME_BYTES, MAX_SHAPE_BYTES, MAX_SQUARE_SIZE, MIN_SQUARE_SIZE)
from reborn_protocol.link3d.scene import (Scene, SceneObject, SkySpec, SunSpec, TerrainSpec, validate_object,
                                          validate_scene)
from reborn_protocol.link3d.terrain import GRID, TerrainBuildError

#: Largest world file read (an explicit 256 x 256 heightmap is well under 1 MiB of JSON).
MAX_FILE_BYTES = 4 << 20
MAX_OBJECTS = 1024
MAX_MATERIALS = 31
#: Heights are 16-bit wire units, 8 per metre: +-4095 m.
MAX_HEIGHT_M = 4095.0
#: Object, spawn and camera coordinates stay inside this box (metres).
MAX_POSITION_M = 1.0e5
MAX_SCALE = 1.0e3
MAX_DEPTH = 32

_BARE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
_TEXT = re.compile(r"^[\x20-\x7e]*$")


class World3DError(ValueError):
    """A world definition that cannot be served."""


@dataclass
class World3DDef:
    """A loaded world: the scene for the links, plus what the TCP side and the relay need."""

    scene: Scene
    heights_info: bytes            # empty when there is no terrain
    half_extent: float             # |x| and |y| a player may reach (metres)
    min_z: float
    max_z: float
    mod_time: int                  # seconds, for the PLO_FILE of heights.info


# -- primitive checks ----------------------------------------------------------------------

def _obj(where: str, v: Any, required: Sequence[str], optional: Sequence[str] = ()) -> Dict[str, Any]:
    if not isinstance(v, dict):
        raise World3DError("%s must be an object" % where)
    unknown = sorted(set(v) - set(required) - set(optional))
    if unknown:
        raise World3DError("%s has unknown keys %s" % (where, ", ".join(map(repr, unknown[:5]))))
    missing = [k for k in required if k not in v]
    if missing:
        raise World3DError("%s needs %s" % (where, ", ".join(missing)))
    return v


def _num(where: str, v: Any, lo: float, hi: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise World3DError("%s must be a number" % where)
    try:
        f = float(v)
    except OverflowError:
        raise World3DError("%s is out of range" % where) from None
    if not math.isfinite(f) or not lo <= f <= hi:
        raise World3DError("%s must be a finite number in %g..%g" % (where, lo, hi))
    return f


def _int(where: str, v: Any, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise World3DError("%s must be an integer in %d..%d" % (where, lo, hi))
    return v


def _vec(where: str, v: Any, n: int, lo: float, hi: float) -> Tuple[float, ...]:
    if not isinstance(v, list) or len(v) != n:
        raise World3DError("%s must be a list of %d numbers" % (where, n))
    return tuple(_num("%s[%d]" % (where, i), x, lo, hi) for i, x in enumerate(v))


def _text(where: str, v: Any, limit: int) -> str:
    if not isinstance(v, str) or len(v) > limit or not _TEXT.match(v):
        raise World3DError("%s must be printable ASCII text of at most %d characters" % (where, limit))
    return v


def _file_name(where: str, v: Any, limit: int, allow_empty: bool = True) -> str:
    """A bare file name (no folder, no `..`): every name here becomes a TCP file request."""
    s = _text(where, v, limit)
    if not s and allow_empty:
        return s
    if not _BARE.match(s) or ".." in s:
        raise World3DError("%s must be a bare file name" % where)
    return s


def _bool(where: str, v: Any) -> bool:
    if not isinstance(v, bool):
        raise World3DError("%s must be true or false" % where)
    return v


# -- terrain -------------------------------------------------------------------------------

def _grid(where: str, v: Any, convert) -> List[List[Any]]:
    # Size first, so a huge or ragged grid costs nothing before it is refused.
    if not isinstance(v, list) or len(v) != GRID:
        raise World3DError("%s must be a list of %d rows" % (where, GRID))
    rows = []
    for y, row in enumerate(v):
        if not isinstance(row, list) or len(row) != GRID:
            raise World3DError("%s row %d must hold %d values" % (where, y, GRID))
        rows.append([convert(x) for x in row])
    return rows


def _height(x: Any) -> float:
    return _num("terrain heightmap value", x, -MAX_HEIGHT_M, MAX_HEIGHT_M)


def generate_hills(seed: int, base: float, amplitude: float, wavelength: float) -> List[List[float]]:
    """Rolling hills from a seed: the same seed gives the same heights (and chunk stamps) every run."""
    rng = random.Random(seed)
    waves = [(rng.uniform(0.6, 1.4) / wavelength, rng.uniform(0.6, 1.4) / wavelength,
              rng.uniform(0, 2 * math.pi), rng.uniform(0, 2 * math.pi), rng.uniform(0.3, 1.0))
             for _ in range(4)]
    norm = sum(w[4] for w in waves)
    out = []
    for y in range(GRID):
        row = []
        for x in range(GRID):
            h = sum(a * math.sin(x * fx + px) * math.cos(y * fy + py) for fx, fy, px, py, a in waves)
            row.append(max(-MAX_HEIGHT_M, min(MAX_HEIGHT_M, base + amplitude * h / norm)))
        out.append(row)
    return out


def _bands(heights: List[List[float]], count: int) -> Optional[List[List[int]]]:
    """Material ids by height band (lowest band first) for a generated terrain."""
    if count <= 1:
        return None
    lo = min(min(r) for r in heights)
    hi = max(max(r) for r in heights)
    step = (hi - lo) / count or 1.0
    return [[min(count - 1, int((h - lo) / step)) for h in row] for row in heights]


def _terrain(v: Any) -> Tuple[TerrainSpec, float, float, float]:
    t = _obj("terrain", v, ("squaresize", "materials"),
             ("generator", "heightmap", "materialmap", "repeat", "name"))
    if ("generator" in t) == ("heightmap" in t):
        raise World3DError("terrain needs exactly one of generator and heightmap")
    square = _int("terrain squaresize", t["squaresize"], MIN_SQUARE_SIZE, MAX_SQUARE_SIZE)
    mats = t["materials"]
    if not isinstance(mats, list) or not 1 <= len(mats) <= MAX_MATERIALS:
        raise World3DError("terrain materials must be a list of 1..%d names" % MAX_MATERIALS)
    materials = [_file_name("terrain material", m, MAX_NAME_BYTES, allow_empty=False) for m in mats]
    repeat = _bool("terrain repeat", t.get("repeat", False))
    name = _text("terrain name", t.get("name", "Terrain"), MAX_NAME_BYTES)
    if "generator" in t:
        if "materialmap" in t:
            raise World3DError("terrain materialmap goes with a heightmap only")
        g = _obj("terrain generator", t["generator"], ("type", "seed"), ("base", "amplitude", "wavelength"))
        if g["type"] != "hills":
            raise World3DError("terrain generator type must be \"hills\"")
        seed = _int("terrain generator seed", g["seed"], 0, (1 << 31) - 1)
        base = _num("terrain generator base", g.get("base", 20.0), -1000.0, 1000.0)
        amplitude = _num("terrain generator amplitude", g.get("amplitude", 12.0), 0.0, 1000.0)
        wavelength = _num("terrain generator wavelength", g.get("wavelength", 40.0), 1.0, 10000.0)
        heights = generate_hills(seed, base, amplitude, wavelength)
        mat_map = _bands(heights, len(materials))
    else:
        heights = _grid("terrain heightmap", t["heightmap"], _height)
        mat_map = None
        if "materialmap" in t:
            mat_map = _grid("terrain materialmap", t["materialmap"],
                            lambda x: _int("terrain materialmap value", x, 0, len(materials) - 1))
    spec = TerrainSpec(heights, mat_map, tuple(materials), square, repeat, name)
    lo = min(min(r) for r in heights)
    hi = max(max(r) for r in heights)
    return spec, 128.0 * square, lo, hi


# -- the rest --------------------------------------------------------------------------------

def _sun(v: Any) -> SunSpec:
    s = _obj("sun", v, (), ("direction", "color", "ambient", "name"))
    d = SunSpec()
    return SunSpec(direction=_vec("sun direction", s.get("direction", list(d.direction)), 3, -1.0, 1.0),
                   color=_vec("sun color", s.get("color", list(d.color)), 4, 0.0, 4.0),
                   ambient=_vec("sun ambient", s.get("ambient", list(d.ambient)), 4, 0.0, 4.0),
                   name=_text("sun name", s.get("name", d.name), MAX_NAME_BYTES))


def _sky(v: Any) -> SkySpec:
    s = _obj("sky", v, (), ("textures", "visibledistance", "fogcolor", "solidcolor", "name"))
    d = SkySpec()
    textures = d.textures
    if "textures" in s:
        tx = s["textures"]
        if not isinstance(tx, list) or len(tx) != 6:
            raise World3DError("sky textures must be a list of six names (front, right, back, left, top, bottom)")
        textures = ",".join(_file_name("sky texture", n, MAX_NAME_BYTES) for n in tx)
    return SkySpec(textures=textures,
                   visible_distance=_num("sky visibledistance", s.get("visibledistance", d.visible_distance),
                                         1.0, 1.0e5),
                   fog_color=_vec("sky fogcolor", s.get("fogcolor", list(d.fog_color)), 3, 0.0, 1.0),
                   solid_color=_vec("sky solidcolor", s.get("solidcolor", list(d.solid_color)), 3, 0.0, 1.0),
                   name=_text("sky name", s.get("name", d.name), MAX_NAME_BYTES))


def _objects(v: Any) -> List[SceneObject]:
    if not isinstance(v, list) or len(v) > MAX_OBJECTS:
        raise World3DError("objects must be a list of at most %d objects" % MAX_OBJECTS)
    out = []
    names = set()
    for i, raw in enumerate(v):
        where = "object %d" % i
        o = _obj(where, raw, ("name", "position"), ("shape", "skin", "rotation", "scale"))
        name = _text(where + " name", o["name"], MAX_NAME_BYTES)
        if not name or name.lower() in names:
            raise World3DError("%s name must be non-empty and unique" % where)
        names.add(name.lower())
        rot = _vec(where + " rotation", o.get("rotation", [0, 0, 1, 0]), 4, -1.0e3, 1.0e3)
        if not any(rot[:3]):
            raise World3DError("%s rotation axis must not be zero" % where)
        obj = SceneObject(("world", i), name=name,
                          shape=_file_name(where + " shape", o.get("shape", ""), MAX_SHAPE_BYTES),
                          skin=_file_name(where + " skin", o.get("skin", ""), MAX_SHAPE_BYTES),
                          position=_vec(where + " position", o["position"], 3, -MAX_POSITION_M, MAX_POSITION_M),
                          axis=rot[:3], angle=rot[3],
                          scale=_vec(where + " scale", o.get("scale", [0, 0, 0]), 3, 0.0, MAX_SCALE),
                          flags=0x08 | 0x40)
        validate_object(obj)
        out.append(obj)
    return out


def _no_constants(name: str) -> Any:
    raise World3DError("non-finite number %s" % name)


def parse_world3d(text: str, mod_time: int = 0) -> World3DDef:
    """Check and build a world from the JSON text; raises :class:`World3DError`."""
    try:
        data = json.loads(text, parse_constant=_no_constants)
    except World3DError:
        raise
    except (ValueError, RecursionError) as exc:   # JSON syntax, too many digits, too deep
        raise World3DError("not valid JSON: %s" % str(exc)[:120]) from None
    w = _obj("world", data, ("spawn",), ("terrain", "sun", "sky", "objects", "camera", "playershape"))
    terrain = None
    half, lo, hi = 1024.0, 0.0, 0.0
    if "terrain" in w:
        terrain, half, lo, hi = _terrain(w["terrain"])
    scene = Scene(terrain=terrain,
                  sun=_sun(w["sun"]) if "sun" in w else None,
                  sky=_sky(w["sky"]) if "sky" in w else None,
                  objects=_objects(w.get("objects", [])),
                  spawn=_vec("spawn", w["spawn"], 3, -MAX_POSITION_M, MAX_POSITION_M),
                  camera_offset=_vec("camera", w.get("camera", [0.0, -5.0, 2.0]), 3, -100.0, 100.0),
                  player_shape=_file_name("playershape", w.get("playershape", ""), MAX_SHAPE_BYTES))
    min_z, max_z = lo - 100.0, hi + 1000.0
    sx, sy, sz = scene.spawn
    if abs(sx) > half or abs(sy) > half or not min_z <= sz <= max_z:
        raise World3DError("spawn is outside the terrain")
    try:
        validate_scene(scene)
        heights_info = terrain.compile().heights_info if terrain is not None else b""
    except (ValueError, TerrainBuildError) as exc:
        raise World3DError(str(exc)[:200]) from None
    return World3DDef(scene, heights_info, half, min_z, max_z, int(mod_time))


def load_world3d(path: Path) -> World3DDef:
    """Read and build the world at ``path`` (already confined by the caller)."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise World3DError("cannot open the world file: %s" % exc.strerror) from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not (st.st_mode & 0o170000) == 0o100000:
            raise World3DError("the world file is not a regular file")
        raw = f.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise World3DError("the world file is larger than %d bytes" % MAX_FILE_BYTES)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise World3DError("the world file is not UTF-8") from None
    return parse_world3d(text, int(st.st_mtime))
