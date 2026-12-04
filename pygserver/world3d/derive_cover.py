"""Ground cover for a derived world: grass the client grows itself from a few replicator boxes.

The replicator contract (third-party/Graal_analysis/torque/replicators-512.md, grass-512-sweep-2026-11-27.md,
all evidence class lab/binary read, no real client has seen this server's bytes):

* the client grows cover in 8 m cells around its own object, out to ``radius`` cells, in a cell
  only when the cell's *corner* lies in the box (``boxmin.x <= x < boxmax.x``, same for y), and
  places its pieces within +-4 m of that corner. So a box is exact only to whole cells: a cell
  whose corner is allowed can put a piece up to 4 m outside the box's edge;
* the client's box test is on the cell's corner ONLY (reborn_protocol link3d/replicate.py
  ``block_rect``; the notes: "a box of (-1,-1) to (1,1) allows only the one cell whose corner is at the
  world origin"). There is no x/y test on each piece, only the ground's z band and slope, so a box
  cannot cut through a cell: the plan is on the 8 m cell grid;
* cell (a, b) has its corner at (8a, 8b) metres of the 3D world and owns the 8 x 8 m square round it,
  tiles x in [8a - 4, 8a + 4) and y likewise (3D x is column - 128, 3D y is row - 128, north up: the
  frozen ``Y_SIGN`` is already in the terrain rows, see ``tilemap``). A cell is used when at least
  :data:`MIN_CELL_GRASS` of its 64 tiles are usable grass (ground class, grass material, not raised,
  clear of doors, signs and chests). Pieces of a used cell also land on its other tiles (mostly the
  grass material under a house, wall or tree, hidden or at the foot of the object). Used cells are
  covered with disjoint rectangles, largest first; cells a0..a1 by b0..b1 become the box
  ``[8*a0, 8*a1 + 1) x [8*b0, 8*b1 + 1)`` (corner coordinates), which admits exactly those corners;
* the rectangles are disjoint, so a player stands in the reach of at most ``(2 * RADIUS + 1) ** 2``
  cells of cover whatever the number of replicators: at most ``that * COUNT_MAX`` pieces, fewer near a box's edge.

Left to the client: ground that is not terrain (allow flags) and the slope limit; the box z range
keeps pieces off the plateaus. ``surface_type`` stays -1 (its meaning is [inf] in the notes).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from reborn_protocol.link3d.scene import MAX_REPLICATORS

from .tilemap import GRID_HALF, GRID_SQUARES, tile_cell

CELL = 8
#: Reach in cells round the player and pieces per cell (min, max): at most 81 * 100 = 8100 pieces in reach.
RADIUS = 4
COUNT_MIN, COUNT_MAX = 49, 100
#: The client draws a card 0.6 m wide and high times the piece scale: 0.54 to 0.84 m.
SCALE_MIN, SCALE_MAX = 0.9, 1.4
#: Metres above the ground the flat pieces lie, against z fighting.
OFFSET_Z = 0.03
SLOPE_DEG = 30
#: The ground height band cover may grow in (plateaus stand at 2.5 m, ground at 0 m).
Z_MIN, Z_MAX = -1, 2
KIND = "DynamicGrassReplicator"
TEXTURE = "tuft.png"
#: Objects that do not (all) stand on blocking tiles: cover keeps ``max(scale x, y) / 2 + 1`` tiles off their
#: position (their scale is in tiles). The other kinds stand on blocking tiles, which are not grass ground.
LOOSE_KINDS = ("door", "sign", "chest")
#: A cell is used when at least this share of its 64 tiles is usable grass: the client's box test is on a
#: cell's corner only (replicate.py ``block_rect``, the notes: "a cell grows only if its corner lies inside
#: the box"), so pieces of a used cell also land on its other tiles, up to 4 m from the corner.
MIN_CELL_GRASS = 0.6
#: A cell holding more than this many sand or swamp tiles is left bare (their pieces would stand on sand).
MAX_CELL_BARE = 4
#: Objects whose own tiles still count as grass (the ground at their foot is grass material).
#: Off: on chicken it adds 9 points of coverage at 16 boxes (61 to 70 %), under the 10 we asked for.
TOLERATE_OBJECT_FOOT = False
TOLERATED_KINDS = ("tree", "bush", "boulder")
#: What the scene holds at most (the link's own cap).
MAX_COVER = MAX_REPLICATORS

#: Cell index of 3D coordinate x metres: floor((x + 4) / 8); cells a = -16 .. 15 cover the terrain.
CELLS = GRID_SQUARES // CELL
_ORIGIN = GRID_HALF // CELL            # cell a is column a + 16 of the cell mask


@dataclass
class Cover:
    """The planned rectangles of cells (column and row indices into the 32 x 32 cell mask, inclusive)."""

    rects: List[Tuple[int, int, int, int]]          # (c0, r0, c1, r1)
    usable_cells: int = 0                           # cells with at least MIN_CELL_GRASS usable tiles
    covered_grass: int = 0                          # usable tiles inside the used cells' squares
    covered_cells: int = 0
    grass_tiles: int = 0                            # walkable grass tiles on the map
    object_tiles: int = 0                           # of the grass tiles, those kept off by objects
    dropped_for_cap: int = 0

    @property
    def covered_tiles(self) -> int:
        return self.covered_cells * CELL * CELL


def _largest_rectangle(mask: Sequence[Sequence[bool]]) -> Tuple[int, int, int, int]:
    """The largest-area all-True rectangle (c0, r0, c1, r1), or (0, 0, -1, -1) when none; the first by
    (area, then smaller row, then smaller column) wins, so the result is deterministic."""
    n = len(mask)
    heights = [0] * n
    best = (0, 0, 0, -1, -1)         # area, r0, c0 ..
    best_key = None
    for r in range(n):
        for c in range(n):
            heights[c] = heights[c] + 1 if mask[r][c] else 0
        stack: List[Tuple[int, int]] = []        # (start column, height)
        for c in range(n + 1):
            h = heights[c] if c < n else 0
            start = c
            while stack and stack[-1][1] >= h:
                s, sh = stack.pop()
                area = sh * (c - s)
                if sh > 0:
                    key = (area, -(r - sh + 1), -s)
                    if best_key is None or key > best_key:
                        best_key = key
                        best = (area, r - sh + 1, s, c - 1, r)
                start = s
            stack.append((start, h))
    if best_key is None:
        return (0, 0, -1, -1)
    _, r0, c0, c1, r1 = best
    return (c0, r0, c1, r1)


def _prefix(mask: Sequence[Sequence[bool]]) -> List[List[int]]:
    n = GRID_SQUARES
    pre = [[0] * (n + 1) for _ in range(n + 1)]
    for j in range(n):
        run = 0
        row = mask[j]
        for i in range(n):
            run += 1 if row[i] else 0
            pre[j + 1][i + 1] = pre[j][i + 1] + run
    return pre


def plan(grass_ok: Sequence[Sequence[bool]], limit: int = MAX_COVER, min_grass: float = -1.0,
         bare: Optional[Sequence[Sequence[bool]]] = None, max_bare: int = -1) -> Cover:
    """Plan the rectangles from the walkable-grass tile mask (``[row j][column i]``, 256 x 256); ``bare``
    marks sand and swamp tiles, and a cell holding more than ``max_bare`` (default :data:`MAX_CELL_BARE`)
    of them is not used."""
    n = GRID_SQUARES
    allowed_bare = MAX_CELL_BARE if max_bare < 0 else max_bare
    bare_pre = _prefix(bare) if bare is not None else None
    pre = _prefix(grass_ok)      # prefix sums of the grass tiles, to test a cell's 64 tiles at once
    half = CELL // 2
    need = max(1, -(-int((MIN_CELL_GRASS if min_grass < 0 else min_grass) * CELL * CELL * 1000) // 1000))
    mask = [[False] * CELLS for _ in range(CELLS)]
    for r in range(CELLS):
        j0 = (r - _ORIGIN) * CELL + GRID_HALF - half
        for c in range(CELLS):
            i0 = (c - _ORIGIN) * CELL + GRID_HALF - half
            if i0 < 0 or j0 < 0 or i0 + CELL > n or j0 + CELL > n:
                continue
            total = pre[j0 + CELL][i0 + CELL] - pre[j0][i0 + CELL] - pre[j0 + CELL][i0] + pre[j0][i0]
            mask[r][c] = total >= need
            if mask[r][c] and bare_pre is not None:
                held = (bare_pre[j0 + CELL][i0 + CELL] - bare_pre[j0][i0 + CELL] - bare_pre[j0 + CELL][i0]
                        + bare_pre[j0][i0])
                mask[r][c] = held <= allowed_bare
    usable = sum(map(sum, mask))
    rects: List[Tuple[int, int, int, int]] = []
    covered = 0
    work = [row[:] for row in mask]
    while len(rects) < limit:
        c0, r0, c1, r1 = _largest_rectangle(work)
        if c1 < c0:
            break
        rects.append((c0, r0, c1, r1))
        covered += (c1 - c0 + 1) * (r1 - r0 + 1)
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                work[r][c] = False
    inside = 0
    for c0, r0, c1, r1 in rects:
        for r in range(r0, r1 + 1):
            j0 = (r - _ORIGIN) * CELL + GRID_HALF - half
            for c in range(c0, c1 + 1):
                i0 = (c - _ORIGIN) * CELL + GRID_HALF - half
                inside += pre[j0 + CELL][i0 + CELL] - pre[j0][i0 + CELL] - pre[j0 + CELL][i0] + pre[j0][i0]
    return Cover(rects, usable_cells=usable, covered_grass=inside, covered_cells=covered,
                 grass_tiles=sum(map(sum, grass_ok)), dropped_for_cap=usable - covered)


def grass_tiles(classes, materials, plateau, grass_class: int, grass_material: int,
                objects: Sequence[Any], window: Any = None, tolerate: bool = False) -> Tuple[List[List[bool]], int]:
    """Walkable grass tiles: ground class, grass material, not a raised cell, and not within
    the margin of a :data:`LOOSE_KINDS` object (``o.x``, ``o.y`` in 3D metres; every other object's
    own cell too). With ``tolerate`` (and the ``window`` the tiles are mapped by) the tiles of
    :data:`TOLERATED_KINDS` objects that lie on grass material count as usable too. Returns the mask
    and how many grass tiles the loose objects removed."""
    n = GRID_SQUARES
    ok = [[classes[j][i] == grass_class and materials[j][i] == grass_material and not plateau[j][i]
           for i in range(n)] for j in range(n)]
    if tolerate and window is not None:
        for o in objects:
            if o.kind in TOLERATED_KINDS:
                for wx, wy in o.tiles:
                    ci, cj = tile_cell(window, wx, wy)
                    if 0 <= ci < n and 0 <= cj < n and materials[cj][ci] == grass_material and not plateau[cj][ci]:
                        ok[cj][ci] = True
    removed = 0
    for o in objects:
        ci, cj = int(o.x // 1) + GRID_HALF, int(o.y // 1) + GRID_HALF
        margin = int(max(o.scale[0], o.scale[1]) / 2.0) + 1 if o.kind in LOOSE_KINDS else 0
        if o.kind in TOLERATED_KINDS and tolerate:
            continue
        for j in range(max(cj - margin, 0), min(cj + margin + 1, n)):
            row = ok[j]
            for i in range(max(ci - margin, 0), min(ci + margin + 1, n)):
                if row[i]:
                    row[i] = False
                    removed += 1
    return ok, removed


def world_entries(cover: Cover) -> List[Dict[str, Any]]:
    """The ``replicators`` entries of the world file (see ``config3d._replicators``)."""
    out = []
    for k, (c0, r0, c1, r1) in enumerate(cover.rects):
        a0, a1, b0, b1 = c0 - _ORIGIN, c1 - _ORIGIN, r0 - _ORIGIN, r1 - _ORIGIN
        out.append({"name": "Grass%d" % (k + 1), "kind": KIND, "shapes": TEXTURE, "seed": k + 1,
                    "radius": RADIUS, "count": [COUNT_MIN, COUNT_MAX], "scale": [SCALE_MIN, SCALE_MAX],
                    "offsetz": OFFSET_Z, "slope": SLOPE_DEG,
                    "box": [CELL * a0, CELL * b0, CELL * a1 + 1, CELL * b1 + 1], "z": [Z_MIN, Z_MAX]})
    return out
