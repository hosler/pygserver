"""A 3D world derived from the server's own 2D tiles ("one world, two views", stages 1 and 2).

Terrain, water and scene objects (``derive_objects``: doors, signs, chests, houses, trees, rocks,
bushes, walls); no players. The result is a ``World3DDef`` built from a world dict by the same
``parse_world3d`` that reads a world file, so a derived world passes exactly the validation of a
loaded one.

From the tiles (the tile-type table the server picks per level, ``tiletypes.strict_tile_type``,
read through ``Level.tile_type_at`` as the 2D collision does):

* classes per tile: WATER (11), LAVA (12), SWAMP (6), BLOCK (the tile types a 2D walker cannot enter:
  4 and 20 and up, ``derive_objects.BLOCKING_TYPES``, the cross-play bridge's rule), else GROUND;
  a tile outside the map, or in a window cell the gmap leaves empty, is flat BORDER ground. Past the
  window (the terrain is 256 x 256 m, a window up to 4 x 4 segments) the sea goes on to the terrain
  edge, but not on a side where the gmap has more segments, and the first :data:`EDGE_RING` cells of
  that sea are blocking rock: the map's edge (:func:`_extend_sea`);
* tile heights: ground 0 m, water -1.0 m, lava -0.5 m. Every blocking tile that no kept object
  explains is rock :data:`H_PLATEAU` high (:func:`_raised`): the natural masses (shore cliffs, ledges),
  leftovers, the edge ring and the tiles of objects dropped for a slope or the cap. Houses, trees,
  fences and the rest stay flat (they are objects whose boxes are fitted to their tiles: ``derive_objects``);
* corner heights (the 256 x 256 sample grid, sample (i, j) at x = i - 128, y = j - 128): the mean of
  the four tiles around the corner (rock counted as ground), then one 3 x 3 blur, except at corners
  that touch water or lava, so shores keep their depth. Rounded to 1/8 m (the wire unit). Then the
  rock: a corner all four of whose cells are rock is at H_PLATEAU, and so is every corner of a rock
  cell that has no such corner (:func:`_rock_corners`). So the slope of a mass lies inside its own
  outermost cells, starting at the blocking tiles' edge, and is steeper than any walking ground: the
  3D client reads such a square as a wall (pyReborn ``pyreborn3d/collide.py`` ``cliff_under``). A line
  one tile wide stands at full height with its slope on the cells beside it. The corners under a house
  footprint are then set to one level (their median), so a building stands on flat ground;
* materials per cell: rock on plateaus, sand on water, within one tile of water and on tile type 8
  (near water), dirt for swamp, lava and the configured path tile ids, grass elsewhere. Paths are
  grass unless ``path_tiles`` names tile ids (they are tileset specific: no default set);
* water: the water cells merged into rectangles (row runs, merged while consecutive rows share the
  same span), each grown by :data:`WATER_MARGIN` so the surface meets the sloping shore. Over the
  scene's cap, one block per connected area (its bounding box: land above the surface hides the
  extra), and over the cap again the largest ones.

* ground cover (``world3dgrass``, :mod:`.derive_cover`): the walkable grass tiles cut into 8 m cells and
  covered with up to 16 replicator boxes, written as the world file's ``replicators``;
* objects: every object is placed with ``ground`` (the server adds the terrain height at its centre to
  the object's z), so none floats or sinks; names are made from world tile coordinates, so they are
  the same on every run.

The grid has 256 samples per axis, so the east and north edge cells reuse the last sample.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from reborn_protocol import coords
from reborn_protocol.link3d.scene import MAX_WATERS

from . import derive_cover, derive_objects, tilemap
from .derive_objects import Features
from .tilemap import GRID_SQUARES, Window

#: Bump when the output for the same input changes: it is part of the cache key.
DERIVE_VERSION = 10

GROUND, WATER, LAVA, SWAMP, BLOCK, BORDER = range(6)
CLASS_NAMES = ("ground", "water", "lava", "swamp", "block", "border")

#: Tile type numbers (pygserver/tiletypes.py, GServer-v2 LevelTileTypes.h).
TYPE_SWAMP = 6
TYPE_NEAR_WATER = 8
TYPE_WATER = 11
TYPE_LAVA = 12

H_GROUND = 0.0
H_WATER = -1.0
H_LAVA = -0.5
H_PLATEAU = 2.5
WATER_SURFACE = -0.25
WATER_DEPTH = 2.0
#: Tiles a water block reaches past its water tiles, over the sloping shore.
WATER_MARGIN = 1
#: Cells of rock round the map's edge where the sea goes on past it (:func:`_extend_sea`): two, so the
#: ring is a mass whose slope lies inside it, starting at the map's edge.
EDGE_RING = 2
HEIGHT_STEP = 8.0

MATERIALS = ("grass", "sand", "rock", "dirt", "stone")
GRASS, SAND, ROCK, DIRT = 0, 1, 2, 3
WATER_TEXTURE = "water"


logger = logging.getLogger(__name__)


class DeriveError(ValueError):
    """A source the world cannot be derived from."""


@dataclass
class Segment:
    """One 64 x 64 level: tile ids and the tile types the server reads for them (row-major, 4096 each)."""

    ids: Sequence[int]
    types: Sequence[int]


@dataclass
class DeriveInput:
    window: Window
    segments: Dict[Tuple[int, int], Segment]        # by gmap cell; missing cells are border
    #: the start position: (gx, gy, local x, local y), or None for the window centre
    start: Optional[Tuple[int, int, float, float]] = None
    path_tiles: frozenset = frozenset()
    #: the map's size in tiles (clamps nothing here; kept so the tool can print it)
    extent: Tuple[int, int] = (0, 0)
    #: the level links, signs and chests in world tiles; None: no objects from level data
    features: Optional[Features] = None
    #: False: terrain and water only
    objects: bool = True
    #: False: no ground cover (``world3dgrass`` off); the world is then what version 6 made
    grass: bool = True


@dataclass
class Derived:
    """The derivation's products before they become a world dict."""

    window: Window
    classes: List[List[int]]            # [cell row][cell column], row j is y = j - 128 (north up)
    heights: List[List[float]]
    materials: List[List[int]]
    water_cells: List[Tuple[int, int, int, int]]    # exact merged rectangles: (i0, j0, width, height)
    water_blocks: List[Tuple[int, int, int, int]]   # what the scene gets (grown, capped)
    spawn: Tuple[float, float]
    seconds: float = 0.0
    plateau_cells: int = 0              # raised cells on the map (the rock ring past its edge not counted)
    notes: List[str] = field(default_factory=list)
    objects: List[derive_objects.ObjectSpec] = field(default_factory=list)
    object_report: Optional[derive_objects.Report] = None
    edge_cells: int = 0                 # the rock ring past the map's edge (_extend_sea)
    cover: Optional[derive_cover.Cover] = None      # the grass replicator boxes (derive_cover), None: off


def classify(tile_type: int) -> int:
    if tile_type == TYPE_WATER:
        return WATER
    if tile_type == TYPE_LAVA:
        return LAVA
    if tile_type == TYPE_SWAMP:
        return SWAMP
    if tile_type in derive_objects.BLOCKING_TYPES:
        return BLOCK
    return GROUND


def _fill_classes(inp: DeriveInput) -> Tuple[List[List[int]], List[List[bool]], List[List[bool]]]:
    n = GRID_SQUARES
    classes = [[BORDER] * n for _ in range(n)]
    near = [[False] * n for _ in range(n)]
    pathy = [[False] * n for _ in range(n)]
    size = coords.LEVEL_SIZE
    for (gx, gy), seg in inp.segments.items():
        if not inp.window.contains_segment(gx, gy):
            continue
        ci0, cj0 = tilemap.tile_cell(inp.window, gx * size, gy * size)   # the segment's north-west tile
        types, ids = seg.types, seg.ids
        for ly in range(size):
            row_c = classes[cj0 - ly]            # one tile row south is one cell row down (y is flipped)
            row_n = near[cj0 - ly]
            row_p = pathy[cj0 - ly]
            base = ly * size
            for lx in range(size):
                t = types[base + lx]
                row_c[ci0 + lx] = classify(t)
                if t == TYPE_NEAR_WATER:
                    row_n[ci0 + lx] = True
                if ids[base + lx] in inp.path_tiles:
                    row_p[ci0 + lx] = True
    _extend_sea(inp, classes)
    return classes, near, pathy


def _extend_sea(inp: DeriveInput, classes: List[List[int]]) -> None:
    """Fill the terrain past the window with sea, out to the terrain edge.

    The 3D world ends at the map: where the window is smaller than the 256 x 256 terrain, the rest
    is sea (water class, so lowered ground and a water block) instead of a bare green frame. A
    side where the gmap goes on past the window (more segments there) keeps its bare border: that
    is land the window just does not show. Cells in a window segment the gmap leaves empty are
    never changed.

    The map's own edge is a wall for a walker (off the map the 2D tiles are BLOCKING, the bridge's
    rule): the first :data:`EDGE_RING` cells of sea past it are blocking rock, so the terrain shows
    the 3D client where the edge is (it rises like any unexplained blocking tile)."""
    n = GRID_SQUARES
    w = inp.window
    size = coords.LEVEL_SIZE
    i0, i1, j0, j1 = _window_cells(w)
    ext_x, ext_y = inp.extent
    west = w.gx0 > 0
    north = w.gy0 > 0                       # smaller gy is north
    east = (w.gx0 + w.cols) * size < ext_x
    south = (w.gy0 + w.rows) * size < ext_y
    for j in range(n):
        # 2D north is the larger row index j (north up in 3D)
        if (j >= j1 and north) or (j < j0 and south):
            continue
        row = classes[j]
        inside_rows = j0 <= j < j1
        for i in range(n):
            if inside_rows and i0 <= i < i1:
                continue
            if (i < i0 and west) or (i >= i1 and east):
                continue
            gap = max(i0 - i, i - (i1 - 1), j0 - j, j - (j1 - 1))      # cells past the window's edge
            row[i] = BLOCK if gap <= EDGE_RING else WATER


def _window_cells(w: Window) -> Tuple[int, int, int, int]:
    """(i0, i1, j0, j1): the window's cells are columns i0 <= i < i1 and rows j0 <= j < j1."""
    size = coords.LEVEL_SIZE
    ci0, cj_top = tilemap.tile_cell(w, w.gx0 * size, w.gy0 * size)     # the window's north-west cell
    return ci0, ci0 + w.cols * size, cj_top - w.rows * size + 1, cj_top + 1


def _raised(classes: List[List[int]], explained: Optional[List[List[bool]]] = None) -> List[List[bool]]:
    """Cells of blocking tiles that no object explains: the 2D tiles stop a walker there, so the
    terrain rises as rock (:func:`_corner_heights`)."""
    return [[c == BLOCK and not (explained is not None and explained[j][i]) for i, c in enumerate(row)]
            for j, row in enumerate(classes)]


def _tile_heights(classes: List[List[int]]) -> List[List[float]]:
    """Tile heights before the rock rises: raised cells count as ground here."""
    table = {WATER: H_WATER, LAVA: H_LAVA}
    return [[table.get(c, H_GROUND) for c in row] for row in classes]


def _rock_corners(raised: List[List[bool]]) -> List[List[bool]]:
    """Corners that stand at H_PLATEAU: those all four of whose cells are raised, and every corner of a
    raised cell that has no such corner (a line one tile wide). So a mass's outermost raised cells
    are the slope, which starts at the blocking tiles' edge, and a thin line stands at full height on
    its own tiles with its slope in the cells beside it."""
    n = GRID_SQUARES

    def cell(i: int, j: int) -> bool:
        return 0 <= i < n and 0 <= j < n and raised[j][i]
    # corner (i, j) is the lower-left corner of cell (i, j): it touches cells (i-1..i, j-1..j)
    full = [[cell(i - 1, j - 1) and cell(i, j - 1) and cell(i - 1, j) and cell(i, j) for i in range(n)]
            for j in range(n)]
    out = [row[:] for row in full]
    for j in range(n):
        for i in range(n):
            if not raised[j][i]:
                continue
            corners = [(i + di, j + dj) for dj in (0, 1) for di in (0, 1) if i + di < n and j + dj < n]
            if not any(full[cj][ci] for ci, cj in corners):
                for ci, cj in corners:
                    out[cj][ci] = True
    return out


def _corner_heights(tiles: List[List[float]], classes: List[List[int]],
                    raised: Optional[List[List[bool]]] = None) -> List[List[float]]:
    n = GRID_SQUARES
    last = n - 1
    # corner (i, j) is the lower-left corner of cell (i, j): it touches cells (i-1..i, j-1..j)
    raw = []
    for j in range(n):
        a = tiles[max(j - 1, 0)]
        b = tiles[j]
        raw.append([(a[max(i - 1, 0)] + a[i] + b[max(i - 1, 0)] + b[i]) / 4.0 for i in range(n)])
    low = [[classes[j][i] in (WATER, LAVA) for i in range(n)] for j in range(n)]
    wet = [[False] * n for _ in range(n)]       # corners that touch water or lava
    for j in range(n):
        for i in range(n):
            if low[j][i]:
                for dj in (0, 1):
                    for di in (0, 1):
                        if j + dj < n and i + di < n:
                            wet[j + dj][i + di] = True
    # separable 3 x 3 blur, edges clamped
    horiz = [[(row[max(i - 1, 0)] + row[i] + row[min(i + 1, last)]) / 3.0 for i in range(n)] for row in raw]
    rock = _rock_corners(raised) if raised is not None else None
    out: List[List[float]] = []
    for j in range(n):
        up, mid, dn = horiz[max(j - 1, 0)], horiz[j], horiz[min(j + 1, last)]
        w = wet[j]
        r = raw[j]
        out.append([H_PLATEAU if rock is not None and rock[j][i]
                    else round(r[i] * HEIGHT_STEP) / HEIGHT_STEP if w[i]
                    else round((up[i] + mid[i] + dn[i]) / 3.0 * HEIGHT_STEP) / HEIGHT_STEP
                    for i in range(n)])
    return out


def _flatten_footprints(heights: List[List[float]], window: Window,
                        footprints: Sequence[Tuple[int, int, int, int]]) -> None:
    """Set the corners under each house footprint to their median height: the building stands level."""
    n = GRID_SQUARES
    for wx, wy, w, h in footprints:
        ci, cj = tilemap.tile_cell(window, wx, wy)      # the footprint's north-west cell
        i0, i1 = max(ci, 0), min(ci + w, n - 1)
        j0, j1 = max(cj - h + 1, 0), min(cj + 1, n - 1)
        if i0 > i1 or j0 > j1:
            continue
        values = sorted(heights[j][i] for j in range(j0, j1 + 1) for i in range(i0, i1 + 1))
        level = values[len(values) // 2]
        for j in range(j0, j1 + 1):
            row = heights[j]
            for i in range(i0, i1 + 1):
                row[i] = level


def _materials(classes, plateau, near, pathy) -> List[List[int]]:
    n = GRID_SQUARES
    water = [[c == WATER for c in row] for row in classes]
    out = []
    for j in range(n):
        row = []
        for i in range(n):
            c = classes[j][i]
            if plateau[j][i]:
                m = ROCK
            elif c == WATER or near[j][i]:
                m = SAND
            elif c in (SWAMP, LAVA) or pathy[j][i]:
                m = DIRT
            else:
                m = GRASS
                for dj in (-1, 0, 1):
                    jj = j + dj
                    if 0 <= jj < n:
                        wrow = water[jj]
                        if wrow[i] or (i > 0 and wrow[i - 1]) or (i + 1 < n and wrow[i + 1]):
                            m = SAND
                            break
            row.append(m)
        out.append(row)
    return out


def merge_rectangles(mask: List[List[bool]]) -> List[Tuple[int, int, int, int]]:
    """Cover the True cells exactly with rectangles (i0, j0, width, height): maximal row runs, merged
    with the run above when it has the same span. Deterministic (row-major order)."""
    open_runs: Dict[Tuple[int, int], List[int]] = {}      # (i0, i1) -> [j0, height]
    done: List[Tuple[int, int, int, int]] = []
    for j, row in enumerate(mask + [[False] * GRID_SQUARES]):
        runs = []
        i = 0
        n = len(row)
        while i < n:
            if row[i]:
                k = i
                while k + 1 < n and row[k + 1]:
                    k += 1
                runs.append((i, k))
                i = k + 1
            else:
                i += 1
        carried: Dict[Tuple[int, int], List[int]] = {}
        for run in runs:
            if run in open_runs:
                carried[run] = open_runs.pop(run)
                carried[run][1] += 1
            else:
                carried[run] = [j, 1]
        for (i0, i1), (j0, h) in open_runs.items():
            done.append((i0, j0, i1 - i0 + 1, h))
        open_runs = carried
    return sorted(done, key=lambda r: (r[1], r[0]))


def _components(mask: List[List[bool]]) -> List[Tuple[int, int, int, int, int]]:
    """Four-connected areas as (i0, j0, width, height, cells) bounding boxes."""
    n = GRID_SQUARES
    seen = [[False] * n for _ in range(n)]
    boxes = []
    for j in range(n):
        for i in range(n):
            if mask[j][i] and not seen[j][i]:
                stack = [(i, j)]
                seen[j][i] = True
                x0 = x1 = i
                y0 = y1 = j
                count = 0
                while stack:
                    x, y = stack.pop()
                    count += 1
                    x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
                    for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                        if 0 <= nx < n and 0 <= ny < n and mask[ny][nx] and not seen[ny][nx]:
                            seen[ny][nx] = True
                            stack.append((nx, ny))
                boxes.append((x0, y0, x1 - x0 + 1, y1 - y0 + 1, count))
    return boxes


def _water_blocks(mask, rects, notes) -> List[Tuple[int, int, int, int]]:
    n = GRID_SQUARES
    if len(rects) > MAX_WATERS:
        boxes = _components(mask)
        notes.append("%d water rectangles over the cap of %d: one block per connected area (%d)"
                     % (len(rects), MAX_WATERS, len(boxes)))
        if len(boxes) > MAX_WATERS:
            boxes = sorted(boxes, key=lambda b: (-b[4], b[1], b[0]))[:MAX_WATERS]
            notes.append("water areas over the cap: the %d largest kept" % MAX_WATERS)
        rects = [b[:4] for b in boxes]
    out = []
    for i0, j0, w, h in rects:
        a, b = max(i0 - WATER_MARGIN, 0), max(j0 - WATER_MARGIN, 0)
        c, d = min(i0 + w + WATER_MARGIN, n), min(j0 + h + WATER_MARGIN, n)
        out.append((a, b, c - a, d - b))
    return sorted(out, key=lambda r: (r[1], r[0]))


def derive(inp: DeriveInput) -> Derived:
    t0 = time.perf_counter()
    classes, near, pathy = _fill_classes(inp)
    rec = None
    explained = None
    if inp.objects:
        rec = derive_objects.recognise(inp.window, inp.segments, inp.features, inp.start)
        explained = [[False] * GRID_SQUARES for _ in range(GRID_SQUARES)]
        for wx, wy in rec.explained:
            ci, cj = tilemap.tile_cell(inp.window, wx, wy)
            if 0 <= ci < GRID_SQUARES and 0 <= cj < GRID_SQUARES:
                explained[cj][ci] = True
    plateau = _raised(classes, explained)
    tile_h = _tile_heights(classes)
    heights = _corner_heights(tile_h, classes, plateau)
    objects: List[derive_objects.ObjectSpec] = []
    if rec is not None:
        _flatten_footprints(heights, inp.window, rec.footprints)
        # objects dropped for standing on a slope leave their tiles to the terrain, which rises there
        from .config3d import ground_height
        objects = derive_objects.drop_sloped(rec.objects, lambda x, y: ground_height(heights, 1, x, y), rec.report)
        kept_ids = {id(o) for o in objects}
        gone = [o for o in rec.objects if id(o) not in kept_ids]
        if any(o.tiles for o in gone) and explained is not None:
            for o in gone:
                for wx, wy in o.tiles:
                    ci, cj = tilemap.tile_cell(inp.window, wx, wy)
                    if 0 <= ci < GRID_SQUARES and 0 <= cj < GRID_SQUARES:
                        explained[cj][ci] = False
            plateau = _raised(classes, explained)
            heights = _corner_heights(tile_h, classes, plateau)
            _flatten_footprints(heights, inp.window, rec.footprints)
    materials = _materials(classes, plateau, near, pathy)
    water_mask = [[c == WATER for c in row] for row in classes]
    rects = merge_rectangles(water_mask)
    notes: List[str] = []
    blocks = _water_blocks(water_mask, rects, notes)
    if inp.start is not None and inp.window.contains_segment(inp.start[0], inp.start[1]):
        spawn = tilemap.local_to_3d(inp.window, inp.start[2], inp.start[3], inp.start[0], inp.start[1])
    else:
        spawn = (0.0, 0.0)
        notes.append("the start position is not in the window: spawn at the window centre")
    if rec is not None and rec.report.dropped:
        notes.append("objects over the cap of %d: dropped %s" % (
            derive_objects.MAX_DERIVED_OBJECTS, ", ".join("%d %s" % (v, k) for k, v in rec.report.dropped.items())))
    i0, i1, j0, j1 = _window_cells(inp.window)
    on_map = sum(sum(row[max(i0, 0):max(i1, 0)]) for row in plateau[max(j0, 0):max(j1, 0)])
    cover = None
    if inp.grass:
        ok, removed = derive_cover.grass_tiles(
            classes, materials, plateau, GROUND, GRASS, objects, inp.window, derive_cover.TOLERATE_OBJECT_FOOT)
        bare = [[classes[j][i] == SWAMP or (classes[j][i] == GROUND and materials[j][i] == SAND)
                 for i in range(GRID_SQUARES)] for j in range(GRID_SQUARES)]
        cover = derive_cover.plan(ok, bare=bare)
        cover.object_tiles = removed
        if cover.dropped_for_cap:
            notes.append("grass cover over the cap of %d replicators: %d usable cells left bare"
                         % (derive_cover.MAX_COVER, cover.dropped_for_cap))
    return Derived(inp.window, classes, heights, materials, rects, blocks, spawn,
                   time.perf_counter() - t0, on_map, notes, objects,
                   rec.report if rec is not None else None, edge_cells=sum(map(sum, plateau)) - on_map,
                   cover=cover)


def to_world_dict(d: Derived) -> Dict[str, Any]:
    """The world file object for a derivation (see ``config3d`` for the format)."""
    water = []
    for k, (i0, j0, w, h) in enumerate(d.water_blocks):
        water.append({"name": "Water%d" % (k + 1), "center": [i0 - 128 + w / 2.0, j0 - 128 + h / 2.0],
                      "size": [float(w), float(h)], "surface": WATER_SURFACE, "depth": WATER_DEPTH,
                      "textures": [WATER_TEXTURE], "opacity": 0.65, "wavemagnitude": 0.1})
    world: Dict[str, Any] = {
        "terrain": {"heightmap": d.heights, "materialmap": d.materials, "squaresize": 1,
                    "materials": list(MATERIALS), "name": "Derived"},
        "sun": {"direction": [0.45, 0.35, -0.82], "color": [1.0, 0.95, 0.85, 1.0],
                "ambient": [0.42, 0.44, 0.5, 1.0]},
        "sky": {"textures": ["sky_fr", "sky_rt", "sky_bk", "sky_lf", "sky_up", "sky_dn"],
                "visibledistance": 700, "fogcolor": [0.62, 0.776, 0.925], "solidcolor": [0.243, 0.439, 0.808]},
        "spawn": [d.spawn[0], d.spawn[1], 0.5], "groundspawn": True,
        "camera": [0, -6, 3], "playershape": "figure.3ds",
    }
    if water:
        world["water"] = water
    if d.objects:
        world["objects"] = [o.as_dict() for o in d.objects]
    if d.cover is not None and d.cover.rects:
        world["replicators"] = derive_cover.world_entries(d.cover)
    return world


def world_text(d: Derived) -> str:
    return json.dumps(to_world_dict(d), separators=(",", ":"), sort_keys=True)


def derive_world(inp: DeriveInput, mod_time: Optional[int] = None):
    """Derive and validate: ``(World3DDef, Derived)``. Raises ``World3DError`` if the result is invalid."""
    from .config3d import parse_world3d
    d = derive(inp)
    return parse_world3d(world_text(d), int(time.time()) if mod_time is None else mod_time), d


# -- from a running server's levels -------------------------------------------------------------------


@dataclass
class Plan:
    """What a source asks for, resolved from the options and the map but with no level read yet."""

    kind: str
    name: str                                   # the gmap or level name
    window: Window
    cells: Dict[Tuple[int, int], str]           # window cell -> level name (only those the map has)
    start: Optional[Tuple[int, int, float, float]]
    extent: Tuple[int, int]
    path_tiles: frozenset


def parse_path_tiles(text: str) -> frozenset:
    out = set()
    for part in str(text or "").split(","):
        part = part.strip()
        if part:
            try:
                value = int(part)
            except ValueError:
                raise DeriveError("world3dpathtiles holds tile ids, not %r" % part[:20]) from None
            if not 0 <= value < 4096:
                raise DeriveError("world3dpathtiles ids are 0..4095")
            out.add(value)
    return frozenset(out)


def _gmap_named(config: Any, world: Any, name: str) -> Any:
    """The gmap, loading it when the server has not yet: the 3D world is built before the server's
    own world load (the list server must see the 3D endpoint), so a gmap listed in the ``gmaps``
    option is read here too. A gmap the option does not list is not used (2D would not serve it)."""
    stem = name[:-5] if name.endswith(".gmap") else name
    gmap = world.get_gmap(stem)
    if gmap is not None:
        return gmap
    for listed in getattr(config, "gmaps", None) or ():
        if listed == name or listed == stem + ".gmap" or listed == stem:
            from ..world import GMap
            try:
                gmap = GMap.load(str(Path(config.levels_dir) / listed))
            except Exception as exc:        # an unreadable file: the caller reports "not loaded"
                logger.warning("gmap %s could not be read for the 3D world: %s", listed, exc)
                return None
            if gmap is None or gmap.width < 1:
                return None
            world.add_gmap(gmap)
            return gmap
    return None


def plan_for(config: Any, world: Any) -> Plan:
    """Resolve ``world3dsource`` / ``world3dwindow`` against the loaded gmaps and levels."""
    try:
        kind, name = tilemap.parse_source(config.world3dsource)
        configured = tilemap.parse_window(config.world3dwindow) if str(config.world3dwindow).strip() else None
    except tilemap.WindowError as exc:
        raise DeriveError(str(exc)) from None
    paths = parse_path_tiles(getattr(config, "world3dpathtiles", ""))
    start_level = getattr(config, "start_level", "")
    sx, sy = float(getattr(config, "start_x", 30.0)), float(getattr(config, "start_y", 30.5))
    if kind == "gmap":
        gmap = _gmap_named(config, world, name)
        if gmap is None:
            raise DeriveError("gmap %r is not loaded (is it listed in the gmaps option and readable?)" % name)
        if gmap.width < 1 or gmap.height < 1:
            raise DeriveError("gmap %r has no size" % name)
        found = gmap.find_level(start_level)
        window = configured or tilemap.default_window(gmap.width, gmap.height,
                                                      found[0] if found else None, found[1] if found else None)
        cells = {cell: lvl for cell, lvl in gmap.grid.items() if window.contains_segment(*cell)}
        start = (found[0], found[1], sx, sy) if found else None
        extent = coords.gmap_extent(gmap.width, gmap.height)
        return Plan(kind, gmap.name, window, cells, start, extent, paths)
    window = configured or Window(0, 0, 1, 1)
    start = (0, 0, sx, sy) if start_level == name else None
    return Plan(kind, name, window, {(0, 0): name} if window.contains_segment(0, 0) else {}, start,
                coords.gmap_extent(1, 1), paths)


def tileset_of(config: Any, level_name: str) -> int:
    """The tile-type table a level reads (``Server::getTilesetTypeForLevel``)."""
    from types import SimpleNamespace
    from ..collision import tileset_type_for_level
    return tileset_type_for_level(config, SimpleNamespace(name=level_name))


def load_input(plan: Plan, config: Any, world: Any) -> DeriveInput:
    """Read the planned levels through the server's loader and tile-type lookup."""
    segments: Dict[Tuple[int, int], Segment] = {}
    features = Features()
    for cell, level_name in sorted(plan.cells.items()):
        level = world.get_level(level_name)
        if level is None:
            raise DeriveError("level %r of the map cannot be loaded" % level_name)
        tileset = tileset_of(config, level_name)
        ids = [level.get_tile(x, y) for y in range(coords.LEVEL_SIZE) for x in range(coords.LEVEL_SIZE)]
        types = [level.tile_type_at(x, y, tileset) for y in range(coords.LEVEL_SIZE)
                 for x in range(coords.LEVEL_SIZE)]
        segments[cell] = Segment(ids, types)
        size = coords.LEVEL_SIZE
        ox, oy = cell[0] * size, cell[1] * size
        for link in level.get_links():
            try:
                features.links.append(derive_objects.LinkFeature(
                    ox + int(link["x"]), oy + int(link["y"]), int(link["width"]), int(link["height"]),
                    str(link.get("dest_level", "")), str(link.get("dest_x", "")), str(link.get("dest_y", ""))))
            except (KeyError, TypeError, ValueError):
                continue
        for (sx, sy), text in sorted(level.get_signs().items()):
            features.signs.append(derive_objects.SignFeature(ox + int(sx), oy + int(sy), str(text)))
        for chest in level.get_chest_defs():
            features.chests.append(derive_objects.ChestFeature(ox + int(chest["x"]), oy + int(chest["y"])))
    return DeriveInput(plan.window, segments, plan.start, plan.path_tiles, plan.extent, features,
                       grass=bool(getattr(config, "world3dgrass", True)))
