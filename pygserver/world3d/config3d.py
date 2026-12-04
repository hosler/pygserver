"""The 3D world definition: ``world3d.json`` read, checked and mapped onto ``link3d.scene``.

pygserver's own format (the reference server has no 3D side). One JSON object::

    {
      "terrain": {
        "generator": {"type": "hills", "seed": 7, "base": 20, "amplitude": 12, "wavelength": 40},
          or "heightmap": [[h, ...] x 256] x 256, metres, with an optional
             "materialmap": [[id, ...] x 256] x 256 (ids index "materials")
        "squaresize": 8,               1..64 metres per square
        "materials": ["grass", ...],   1..31 texture names, written to heights.info
        "flatten": [{"center": [x, y], "radius": 30, "falloff": 20, "height": 14}],   optional
        "assign": {...},               optional, see below
        "repeat": false,               optional
        "name": "Terrain"              optional
      },
      "sun": {"direction": [x, y, z], "color": [r, g, b, a], "ambient": [r, g, b, a]},
      "sky": {"textures": [six names], "visibledistance": 500, "fogcolor": [r, g, b],
              "solidcolor": [r, g, b]},
      "objects": [{"name": "Crate", "shape": "", "skin": "", "position": [x, y, z],
                   "rotation": [ax, ay, az, angle], "scale": [x, y, z]}],
      "spawn": [x, y, z],              "groundspawn": true is optional (z above the terrain)
      "camera": [dx, dy, dz],          optional offset of the follow camera
      "playershape": "",               optional shape of every player's object
      "weapons3d": ["DayNight3D"],     optional: weapons pushed over the 3D text channel
      "water": [{"name": "Pond", "center": [x, y], "size": [sx, sy], "surface": z, "depth": 2,
                 "textures": ["water"], "opacity": 0.6}]       optional, see below
      "replicators": [{"name": "Meadow", "kind": "DynamicGrassReplicator", "shapes": "tuft.png",
                       "box": [x0, y0, x1, y1], "radius": 5, "count": [9, 12]}]   optional, see below
    }

``weapons3d`` names weapons (as the server's weapon files name them) whose compiled GS2 code the
server sends on a player's 3D link after the control object, once per link, and again when the
client asks for one by name. Only weapons listed here (in the running world) are sent, and only ones
with GS2 bytecode; they go over the 3D link alone and are never account weapons. Names
are checked as the text channel will send them (printable, no comma or ``=``, at most 64
bytes); at most 64, no duplicates (case-insensitive).

``water`` lists WaterBlocks (at most ``MAX_WATERS``). ``center`` and ``size`` are the block's
footprint in metres (x, y; the block may overhang the terrain edge but must overlap it, and a
world with no terrain keeps it inside the position box), ``surface`` the z of the water surface
(inside the world's height band) and ``depth`` (default 2) the block's thickness below it.
Optional: ``textures`` (up to five bare file names: surface, specular mask, env over, env under,
shore; missing ones stay empty), ``submerge`` (up to two), ``liquidtype`` (0..255),
``opacity``, ``wavemagnitude``, ``density``, ``viscosity``, ``envintensity``,
``specularpower`` (numbers in -1e4..1e4), ``specular`` ([r, g, b, a], 0..255) and
``ignoreterrain``. Names are unique. The wire layout rests on a static read of the reference
engine reproduction and has not been seen by a real client (see
``reborn_protocol.link3d.objects.write_water_block_update``).

``replicators`` list ground cover the client grows itself (at most ``MAX_REPLICATORS``). ``box`` is
the area in whole metres, ``[x0, y0, x1, y1]`` with x0 < x1 and y0 < y1: the client grows cover in its
8 m cells whose corner lies in it (so pieces reach up to 4 m past the edge). ``kind`` is
``DynamicGrassReplicator`` (default), ``DynamicGrass`` or ``DynamicShapeReplicator``; ``shapes`` the
texture names (grass) or shape names (comma separated bare names). Optional: ``radius`` 1..64 cells
(default 5), ``count`` [min, max] pieces a cell (max 100 grass, 20 shapes; default [9, 12]), ``scale``
[min, max] (uniform, default [1, 1]), ``z`` [lo, hi] metres the ground must lie in, ``slope`` the
steepest ground in degrees (0..90, default 30), ``offsetz``, ``seed`` (default: the list position).
The wire layout and what the client does with each field rest on third-party lab notes; no real
client has been shown this server's bytes.

Grid square (i, j) is at world x = (i - 128) * squaresize, y = (j - 128) * squaresize, so the
world is centred on the origin and a position in metres is the same in every list below.

``flatten`` (generated or explicit heights): each entry eases the ground toward ``height``
(default: the ground height at ``center``) inside ``radius`` metres, blending back over
``falloff`` metres. Entries apply in order. Use it for a village green or a field.

``assign`` gives each square one material (the 3D client draws one texture per square; a
``materialmap`` does the same by hand, and the two exclude each other)::

    "assign": {"default": "grass", "seed": 3,
               "rules": [{"material": "sand", "maxheight": 6},
                         {"material": "rock", "minslope": 0.6},
                         {"material": "dirt", "noise": {"scale": 24, "min": 0.7}}],
               "paths": [{"material": "dirt", "width": 4, "points": [[0, 0], [40, 20]]}]}

A rule matches a square when every limit it names holds: ``minheight``/``maxheight`` (metres),
``minslope``/``maxslope`` (rise over run between neighbouring squares, 0 flat, 1 is 45 degrees)
and ``noise`` ({"scale": metres per blob, "min": 0..1, "max": 0..1} of a smooth noise from
``seed``). The first matching rule wins; ``default`` (a name from ``materials``, the first
one when left out) takes the rest. ``paths`` are painted last: a ribbon of ``width`` metres
along the polyline ``points``. Without ``assign`` and ``materialmap``, a generated terrain
takes its materials by equal height bands, lowest first.

Objects take an optional ``"ground": true``: the z of ``position`` is then metres above the
terrain at (x, y), so a shape can be placed without knowing the height. The world's
``"groundspawn": true`` does the same for ``spawn``.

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
from reborn_protocol.link3d import textproto
from reborn_protocol.link3d.scene import (MAX_REPLICATORS, MAX_WATERS, ReplicatorSpec, Scene, SceneObject, SkySpec,
                                          SunSpec, TerrainSpec, WaterSpec, validate_object, validate_replicator,
                                          validate_scene, validate_water)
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
MAX_WEAPONS3D = 64
#: One water block's footprint, per axis (metres).
MAX_WATER_SIZE_M = 4096.0
MAX_DEPTH = 32
MAX_FLATTEN = 64
MAX_RULES = 64
MAX_PATHS = 64
MAX_PATH_POINTS = 256
#: Square tests a terrain's flatten and path work may cost together (a hostile world is refused).
MAX_TERRAIN_WORK = 3_000_000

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
    weapons3d: Tuple[str, ...] = ()   # weapons pushed on the text channel (see the module doc)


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


def _weapons3d(v: Any) -> Tuple[str, ...]:
    if not isinstance(v, list) or len(v) > MAX_WEAPONS3D:
        raise World3DError("weapons3d must be a list of at most %d names" % MAX_WEAPONS3D)
    seen = set()
    for i, name in enumerate(v):
        where = "weapons3d[%d]" % i
        _text(where, name, MAX_NAME_BYTES)
        try:
            textproto.build_addweapon(name)       # the text channel's own name rule
        except textproto.TextProtoError:
            raise World3DError("%s is not a name the text channel can carry" % where) from None
        if name.lower() in seen:
            raise World3DError("%s repeats a weapon" % where)
        seen.add(name.lower())
    return tuple(v)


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



def _smooth(t: float) -> float:
    t = min(max(t, 0.0), 1.0)
    return t * t * (3.0 - 2.0 * t)


def _hash01(ix: int, iy: int, seed: int) -> float:
    n = (ix * 374761393 + iy * 668265263 + seed * 2246822519) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    n ^= n >> 16
    return n / 4294967295.0


def _noise(x: float, y: float, scale: float, seed: int) -> float:
    """Smooth value noise, 0..1, with blobs about ``scale`` metres across."""
    u, v = x / scale, y / scale
    x0, y0 = math.floor(u), math.floor(v)
    fx, fy = _smooth(u - x0), _smooth(v - y0)
    a = _hash01(x0, y0, seed) * (1 - fx) + _hash01(x0 + 1, y0, seed) * fx
    b = _hash01(x0, y0 + 1, seed) * (1 - fx) + _hash01(x0 + 1, y0 + 1, seed) * fx
    return a * (1 - fy) + b * fy


def ground_height(heights: Sequence[Sequence[float]], square: int, x: float, y: float) -> float:
    """Terrain height at world (x, y): bilinear between the four squares around it, as the 3D
    client walks it. Outside the grid the nearest edge square is used."""
    gx = min(max(x / square + 128.0, 0.0), GRID - 1.0)
    gy = min(max(y / square + 128.0, 0.0), GRID - 1.0)
    sx, sy = min(int(gx), GRID - 2), min(int(gy), GRID - 2)
    tx, ty = gx - sx, gy - sy
    h = heights
    return ((h[sy][sx] * (1 - tx) + h[sy][sx + 1] * tx) * (1 - ty)
            + (h[sy + 1][sx] * (1 - tx) + h[sy + 1][sx + 1] * tx) * ty)


class _Work:
    """A shared budget for square tests, so a hostile world cannot make the load run for minutes."""

    def __init__(self) -> None:
        self.left = MAX_TERRAIN_WORK

    def spend(self, n: int) -> None:
        self.left -= n
        if self.left < 0:
            raise World3DError("terrain flatten, path and material rule work is too expensive (reduce radii, widths or rules)")


def _flatten(heights: List[List[float]], square: int, v: Any, work: _Work) -> None:
    if not isinstance(v, list) or len(v) > MAX_FLATTEN:
        raise World3DError("terrain flatten must be a list of at most %d entries" % MAX_FLATTEN)
    limit = 128.0 * square
    for i, raw in enumerate(v):
        where = "terrain flatten %d" % i
        f = _obj(where, raw, ("center", "radius"), ("falloff", "height"))
        cx, cy = _vec(where + " center", f["center"], 2, -limit, limit)
        radius = _num(where + " radius", f["radius"], 0.0, 2.0 * limit)
        falloff = _num(where + " falloff", f.get("falloff", radius / 2), 0.0, 2.0 * limit)
        target = (_num(where + " height", f["height"], -MAX_HEIGHT_M, MAX_HEIGHT_M) if "height" in f
                  else ground_height(heights, square, cx, cy))
        reach = radius + falloff
        x0 = max(0, int((cx - reach) / square + 128.0))
        x1 = min(GRID - 1, int((cx + reach) / square + 128.0) + 1)
        y0 = max(0, int((cy - reach) / square + 128.0))
        y1 = min(GRID - 1, int((cy + reach) / square + 128.0) + 1)
        work.spend((x1 - x0 + 1) * (y1 - y0 + 1))
        for j in range(y0, y1 + 1):
            wy = (j - 128) * square
            row = heights[j]
            for k in range(x0, x1 + 1):
                d = math.hypot((k - 128) * square - cx, wy - cy)
                w = 1.0 if d <= radius else (1.0 - _smooth((d - radius) / falloff) if falloff > 0 and d < reach
                                             else 0.0)
                if w > 0.0:
                    row[k] = row[k] * (1.0 - w) + target * w


def _material_index(where: str, v: Any, materials: Sequence[str]) -> int:
    if not isinstance(v, str) or v not in materials:
        raise World3DError("%s must name one of the terrain materials" % where)
    return list(materials).index(v)


def _assign(heights: List[List[float]], square: int, materials: Sequence[str], v: Any,
            work: _Work) -> List[List[int]]:
    a = _obj("terrain assign", v, (), ("default", "rules", "paths", "seed"))
    default = _material_index("terrain assign default", a["default"], materials) if "default" in a else 0
    seed = _int("terrain assign seed", a.get("seed", 0), 0, (1 << 31) - 1)
    rules_raw = a.get("rules", [])
    if not isinstance(rules_raw, list) or len(rules_raw) > MAX_RULES:
        raise World3DError("terrain assign rules must be a list of at most %d rules" % MAX_RULES)
    rules = []
    for i, raw in enumerate(rules_raw):
        where = "terrain assign rule %d" % i
        r = _obj(where, raw, ("material",), ("minheight", "maxheight", "minslope", "maxslope", "noise"))
        noise = None
        if "noise" in r:
            n = _obj(where + " noise", r["noise"], ("scale",), ("min", "max"))
            noise = (_num(where + " noise scale", n["scale"], 1.0, 1.0e5),
                     _num(where + " noise min", n.get("min", 0.0), 0.0, 1.0),
                     _num(where + " noise max", n.get("max", 1.0), 0.0, 1.0))
        rules.append((_material_index(where + " material", r["material"], materials),
                      _num(where + " minheight", r.get("minheight", -MAX_HEIGHT_M), -MAX_HEIGHT_M, MAX_HEIGHT_M),
                      _num(where + " maxheight", r.get("maxheight", MAX_HEIGHT_M), -MAX_HEIGHT_M, MAX_HEIGHT_M),
                      _num(where + " minslope", r.get("minslope", 0.0), 0.0, 1.0e3),
                      _num(where + " maxslope", r.get("maxslope", 1.0e3), 0.0, 1.0e3), noise))
    # Charge the rule loop up front: a square costs 1, each rule 1/2 (its range tests) and each
    # distinct noise field 4 (it is evaluated once per square, however many rules share it).
    fields = {(n[0], seed + m) for m, _, _, _, _, n in rules if n is not None}
    work.spend(GRID * GRID * (2 + len(rules) + 8 * len(fields)) // 2)
    ids = [[default] * GRID for _ in range(GRID)]
    for j in range(GRID):
        for k in range(GRID):
            h = heights[j][k]
            dx = (heights[j][min(k + 1, GRID - 1)] - heights[j][max(k - 1, 0)]) / (square * (2 if 0 < k < GRID - 1 else 1))
            dy = (heights[min(j + 1, GRID - 1)][k] - heights[max(j - 1, 0)][k]) / (square * (2 if 0 < j < GRID - 1 else 1))
            slope = math.hypot(dx, dy)
            cache: Dict[Tuple[float, int], float] = {}
            for mat, lo_h, hi_h, lo_s, hi_s, noise in rules:
                if not (lo_h <= h <= hi_h and lo_s <= slope <= hi_s):
                    continue
                if noise is not None:
                    key = (noise[0], seed + mat)
                    value = cache.get(key)
                    if value is None:
                        value = cache[key] = _noise((k - 128) * square, (j - 128) * square, key[0], key[1])
                    if not noise[1] <= value <= noise[2]:
                        continue
                ids[j][k] = mat
                break
    paths = a.get("paths", [])
    if not isinstance(paths, list) or len(paths) > MAX_PATHS:
        raise World3DError("terrain assign paths must be a list of at most %d paths" % MAX_PATHS)
    limit = 128.0 * square
    for i, raw in enumerate(paths):
        where = "terrain assign path %d" % i
        p = _obj(where, raw, ("material", "width", "points"))
        mat = _material_index(where + " material", p["material"], materials)
        half = _num(where + " width", p["width"], 0.1, 256.0) / 2.0
        pts = p["points"]
        if not isinstance(pts, list) or not 1 <= len(pts) <= MAX_PATH_POINTS:
            raise World3DError("%s points must be a list of 1..%d points" % (where, MAX_PATH_POINTS))
        pts = [_vec("%s point %d" % (where, n), pt, 2, -limit, limit) for n, pt in enumerate(pts)]
        for (ax, ay), (bx, by) in zip(pts, pts[1:] or pts):
            x0 = max(0, int((min(ax, bx) - half) / square + 128.0))
            x1 = min(GRID - 1, int((max(ax, bx) + half) / square + 128.0) + 1)
            y0 = max(0, int((min(ay, by) - half) / square + 128.0))
            y1 = min(GRID - 1, int((max(ay, by) + half) / square + 128.0) + 1)
            work.spend((x1 - x0 + 1) * (y1 - y0 + 1))
            ex, ey = bx - ax, by - ay
            length2 = ex * ex + ey * ey
            for j in range(y0, y1 + 1):
                py = (j - 128) * square
                for k in range(x0, x1 + 1):
                    px = (k - 128) * square
                    t = 0.0 if length2 == 0 else min(max(((px - ax) * ex + (py - ay) * ey) / length2, 0.0), 1.0)
                    if math.hypot(px - (ax + ex * t), py - (ay + ey * t)) <= half:
                        ids[j][k] = mat
    return ids


def _terrain(v: Any) -> Tuple[TerrainSpec, float, float, float]:
    t = _obj("terrain", v, ("squaresize", "materials"),
             ("generator", "heightmap", "materialmap", "repeat", "name", "flatten", "assign"))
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
        mat_map = None if "assign" in t else _bands(heights, len(materials))
    else:
        heights = _grid("terrain heightmap", t["heightmap"], _height)
        mat_map = None
        if "materialmap" in t:
            mat_map = _grid("terrain materialmap", t["materialmap"],
                            lambda x: _int("terrain materialmap value", x, 0, len(materials) - 1))
    work = _Work()
    if "flatten" in t:
        _flatten(heights, square, t["flatten"], work)
    if "assign" in t:
        if mat_map is not None:
            raise World3DError("terrain assign and materialmap exclude each other")
        mat_map = _assign(heights, square, materials, t["assign"], work)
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


def _objects(v: Any, terrain: Optional[TerrainSpec] = None) -> List[SceneObject]:
    if not isinstance(v, list) or len(v) > MAX_OBJECTS:
        raise World3DError("objects must be a list of at most %d objects" % MAX_OBJECTS)
    out = []
    names = set()
    for i, raw in enumerate(v):
        where = "object %d" % i
        o = _obj(where, raw, ("name", "position"), ("shape", "skin", "rotation", "scale", "ground"))
        name = _text(where + " name", o["name"], MAX_NAME_BYTES)
        if not name or name.lower() in names:
            raise World3DError("%s name must be non-empty and unique" % where)
        names.add(name.lower())
        rot = _vec(where + " rotation", o.get("rotation", [0, 0, 1, 0]), 4, -1.0e3, 1.0e3)
        if not any(rot[:3]):
            raise World3DError("%s rotation axis must not be zero" % where)
        position = _vec(where + " position", o["position"], 3, -MAX_POSITION_M, MAX_POSITION_M)
        if _bool(where + " ground", o.get("ground", False)):
            if terrain is None:
                raise World3DError("%s ground needs a terrain" % where)
            position = (position[0], position[1], position[2] + ground_height(
                terrain.heights, terrain.square_size, position[0], position[1]))
        obj = SceneObject(("world", i), name=name,
                          shape=_file_name(where + " shape", o.get("shape", ""), MAX_SHAPE_BYTES),
                          skin=_file_name(where + " skin", o.get("skin", ""), MAX_SHAPE_BYTES),
                          position=position,
                          axis=rot[:3], angle=rot[3],
                          scale=_vec(where + " scale", o.get("scale", [0, 0, 0]), 3, 0.0, MAX_SCALE),
                          flags=0x08 | 0x40)
        validate_object(obj)
        out.append(obj)
    return out


def _water(v: Any, terrain: Optional[TerrainSpec], half: float, min_z: float, max_z: float) -> List[WaterSpec]:
    if not isinstance(v, list) or len(v) > MAX_WATERS:
        raise World3DError("water must be a list of at most %d blocks" % MAX_WATERS)
    out: List[WaterSpec] = []
    names = set()
    reach = half if terrain is not None else MAX_POSITION_M
    for i, raw in enumerate(v):
        where = "water %d" % i
        o = _obj(where, raw, ("name", "center", "size", "surface"),
                 ("depth", "textures", "submerge", "liquidtype", "opacity", "wavemagnitude", "density", "viscosity",
                  "envintensity", "specularpower", "specular", "ignoreterrain"))
        name = _text(where + " name", o["name"], MAX_NAME_BYTES)
        if not name or name.lower() in names or not _BARE.match(name):
            raise World3DError("%s name must be a unique, non-empty bare name" % where)
        names.add(name.lower())
        cx, cy = _vec(where + " center", o["center"], 2, -MAX_POSITION_M, MAX_POSITION_M)
        sx, sy = _vec(where + " size", o["size"], 2, 0.5, MAX_WATER_SIZE_M)
        if abs(cx) - sx / 2 > reach or abs(cy) - sy / 2 > reach:
            raise World3DError("%s lies outside the terrain" % where)
        surface = _num(where + " surface", o["surface"], min_z, max_z)
        depth = _num(where + " depth", o.get("depth", 2.0), 0.1, 1000.0)

        def names_of(key: str, limit: int) -> Tuple[str, ...]:
            raw_names = o.get(key, [])
            if not isinstance(raw_names, list) or len(raw_names) > limit:
                raise World3DError("%s %s must be a list of at most %d names" % (where, key, limit))
            got = [_file_name("%s %s" % (where, key), n, MAX_NAME_BYTES, allow_empty=False) for n in raw_names]
            return tuple(got + [""] * (limit - len(got)))

        kw: Dict[str, Any] = {}
        for key, field_name in (("opacity", "opacity"), ("wavemagnitude", "wave_magnitude"), ("density", "density"),
                                ("viscosity", "viscosity"), ("envintensity", "env_map_intensity"),
                                ("specularpower", "specular_power")):
            if key in o:
                kw[field_name] = _num("%s %s" % (where, key), o[key], -1.0e4, 1.0e4)
        if "liquidtype" in o:
            kw["liquid_type"] = _int(where + " liquidtype", o["liquidtype"], 0, 255)
        if "specular" in o:
            if not isinstance(o["specular"], list) or len(o["specular"]) != 4:
                raise World3DError("%s specular must be a list of 4 integers" % where)
            kw["specular_color"] = tuple(_int("%s specular" % where, c, 0, 255) for c in o["specular"])
        if "ignoreterrain" in o:
            kw["ignore_terrain"] = _bool(where + " ignoreterrain", o["ignoreterrain"])
        spec = WaterSpec.pond(("water", i), cx - sx / 2, cy - sy / 2, sx, sy, surface, depth, name=name,
                              textures=names_of("textures", 5), submerge_textures=names_of("submerge", 2), **kw)
        try:
            validate_water(spec)
        except ValueError as exc:
            raise World3DError("%s: %s" % (where, exc)) from None
        out.append(spec)
    return out


def _replicators(v: Any) -> List[ReplicatorSpec]:
    if not isinstance(v, list) or len(v) > MAX_REPLICATORS:
        raise World3DError("replicators must be a list of at most %d entries" % MAX_REPLICATORS)
    out: List[ReplicatorSpec] = []
    names = set()
    for i, raw in enumerate(v):
        where = "replicator %d" % i
        o = _obj(where, raw, ("name", "box", "shapes"),
                 ("kind", "radius", "count", "scale", "z", "slope", "offsetz", "seed"))
        name = _text(where + " name", o["name"], MAX_NAME_BYTES)
        if not name or name.lower() in names:
            raise World3DError("%s name must be non-empty and unique" % where)
        names.add(name.lower())
        box = o["box"]
        if not isinstance(box, list) or len(box) != 4:
            raise World3DError("%s box must be [x0, y0, x1, y1]" % where)
        x0, y0, x1, y1 = (_int("%s box" % where, c, -32767, 32767) for c in box)
        if x0 >= x1 or y0 >= y1:
            raise World3DError("%s box must have x0 < x1 and y0 < y1" % where)
        count = _vec(where + " count", o.get("count", [9, 12]), 2, 0.0, 100.0)
        scale = _vec(where + " scale", o.get("scale", [1.0, 1.0]), 2, 0.0, MAX_SCALE)
        zr = o.get("z", [-32767, 32767])
        if not isinstance(zr, list) or len(zr) != 2:
            raise World3DError("%s z must be [lo, hi]" % where)
        z0, z1 = (_int("%s z" % where, c, -32767, 32767) for c in zr)
        if z0 >= z1:
            raise World3DError("%s z must have lo < hi" % where)
        spec = ReplicatorSpec(
            ("cover", i), kind=_text(where + " kind", o.get("kind", "DynamicGrassReplicator"), 32), name=name,
            position=((x0 + x1) / 2.0, (y0 + y1) / 2.0, 0.0), seed=_int(where + " seed", o.get("seed", i), 0, (1 << 31) - 1),
            shape_files=_text(where + " shapes", o["shapes"], 255),
            radius=_int(where + " radius", o.get("radius", 5), 1, 64),
            min_objects=int(count[0]), max_objects=int(count[1]),
            box_min=(x0, y0, z0), box_max=(x1, y1, z1),
            scale_min=(scale[0],) * 3, scale_max=(scale[1],) * 3,
            offset_z=_num(where + " offsetz", o.get("offsetz", 0.0), -1000.0, 1000.0),
            allowed_slope=_int(where + " slope", o.get("slope", 30), 0, 90))
        if count[0] != int(count[0]) or count[1] != int(count[1]) or count[0] > count[1]:
            raise World3DError("%s count must be two whole numbers, min <= max" % where)
        try:
            validate_replicator(spec)
        except ValueError as exc:
            raise World3DError("%s: %s" % (where, exc)) from None
        out.append(spec)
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
    w = _obj("world", data, ("spawn",), ("terrain", "sun", "sky", "objects", "camera", "playershape", "groundspawn",
                                       "weapons3d", "water", "replicators"))
    terrain = None
    half, lo, hi = 1024.0, 0.0, 0.0
    if "terrain" in w:
        terrain, half, lo, hi = _terrain(w["terrain"])
    spawn = _vec("spawn", w["spawn"], 3, -MAX_POSITION_M, MAX_POSITION_M)
    if _bool("groundspawn", w.get("groundspawn", False)):
        if terrain is None:
            raise World3DError("groundspawn needs a terrain")
        spawn = (spawn[0], spawn[1], spawn[2] + ground_height(terrain.heights, terrain.square_size,
                                                              spawn[0], spawn[1]))
    scene = Scene(terrain=terrain,
                  sun=_sun(w["sun"]) if "sun" in w else None,
                  sky=_sky(w["sky"]) if "sky" in w else None,
                  objects=_objects(w.get("objects", []), terrain),
                  spawn=spawn,
                  camera_offset=_vec("camera", w.get("camera", [0.0, -5.0, 2.0]), 3, -100.0, 100.0),
                  player_shape=_file_name("playershape", w.get("playershape", ""), MAX_SHAPE_BYTES))
    min_z, max_z = lo - 100.0, hi + 1000.0
    scene.waters = _water(w.get("water", []), terrain, half, min_z, max_z)
    scene.replicators = _replicators(w.get("replicators", []))
    sx, sy, sz = scene.spawn
    if abs(sx) > half or abs(sy) > half or not min_z <= sz <= max_z:
        raise World3DError("spawn is outside the terrain")
    try:
        validate_scene(scene)
        heights_info = terrain.compile().heights_info if terrain is not None else b""
    except (ValueError, TerrainBuildError) as exc:
        raise World3DError(str(exc)[:200]) from None
    return World3DDef(scene, heights_info, half, min_z, max_z, int(mod_time),
                      _weapons3d(w.get("weapons3d", [])))


def load_world3d(path: Path) -> World3DDef:
    """Read and build the world at ``path`` (already confined by the caller)."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise World3DError("cannot open the world file: %s" % exc.strerror) from None
    st = os.fstat(fd)
    if not (st.st_mode & 0o170000) == 0o100000:
        os.close(fd)
        raise World3DError("the world file is not a regular file")
    with os.fdopen(fd, "rb") as f:
        raw = f.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise World3DError("the world file is larger than %d bytes" % MAX_FILE_BYTES)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise World3DError("the world file is not UTF-8") from None
    return parse_world3d(text, int(st.st_mtime))
