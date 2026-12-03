"""Scene objects recognised in the 2D data of a gmap ("one world, two views", stage 2).

Pure functions over the same inputs as ``derive``: the tile ids and tile types of the window's
segments plus the level features (links, signs, chests) in world tiles. The result lists objects
with their 3D position, scale and name, the world tiles they explain, and a report by kind.

What is recognised, in priority order (the order a 900 object cap drops from the end):

1. ``door``: a level link with a real destination (a link between two levels of the map is a seam; its
   destination coordinates are the words ``playerx`` / ``playery``, and it is skipped) becomes a flat
   marker on the link rectangle. Marker only: the warp stays on the 2D side. The doorway's tiles are
   not part of the building behind it, so the house ends at the marker.
2. ``sign``: each level sign, a post whose name (the client's floating label) is the sign's first line.
3. ``chest``: each level chest (two tiles square in the 2D client, pyReborn ``game/render_objects.py``).
4. ``house``: a building. Blocking tiles (:data:`BLOCKING_TYPES`) that no pattern explains and that are not a
   shore cliff are cut into rectangles of at least 3 x 3 tiles, largest first (a "maximal rectangle"
   pass per connected mass); a rectangle longer than 12 tiles is cut into equal parts, so a long hall
   is a row of houses. The house shape is picked from four by a hash of its position and scaled to
   the footprint. Evidence: a village's roofs and walls are the big compact blocking masses; trees
   and rocks are found by their tile patterns first, cliffs by the water, so what is left that is
   compact and at least 3 x 3 is a roof. A mass with a door link in it is only the clearest case. A mass
   is a settlement only when walkable ground lies along most of its outline (:data:`HOUSE_MIN_OPEN`) and
   little of the outline is shore cliff (:data:`HOUSE_MAX_CLIFF`): a ledge or cave wall inland of the
   shore is blocking tiles with rock around it, and stays terrain (a plateau).
5. ``tree``: the reference client's big tree is a 6 x 9 stamp from the tileset (top-left tile 0x009,
   ids following the sheet's 16 column layout: see :data:`TREE_STAMPS`); a stamp is found by the first
   two tiles of its second row and the first of its third, because a second row of trees overlaps
   the first one's top and roots.
6. ``boulder`` / ``bush`` / ``vase``: the reference client's 2x2 liftable patterns
   (pyReborn ``pyreborn/liftobjects.py`` ``LIFT_OBJECTS`` rows 0, 2, 3, 4 and ``BUSH_OBJECTS`` row 1,
   transcribed from Preagonal/FourPlay/quattroplay/src/TInitStatics.cpp:1517 and :1506). Row 1 (0x200)
   is the sign board tile: a level sign sits on it, so it is only an object when no level sign is
   near. A run of bushes in one row is one stretched hedge.
7. ``wall``: what is left of a blocking mass after the rectangles, when it is a line of one or
   two tiles (fences, low walls, hedges): wall pieces along it.
8. ``blocker``: any other small blocking leftover (a low stone curb). The tile data
   cannot tell a stump from a rock here, so it does not try. A ragged line of leftovers (a fence ring,
   a dotted hedge) is cut into straight runs of three tiles or more first, and each run is a wall.

A door marker is kept only within :data:`DOOR_ATTACH_TILES` tiles of a house and is moved flush against
that house's wall, so none floats in a gap; a doorway with no building near it is not drawn.

Blocking tiles within :data:`SHORE` tiles of water or the map's edge are the natural cliffs: no object,
and the terrain derive keeps them as plateaus. Every blocking tile an object takes is "explained" and
is not raised as a plateau (that is what made houses into rock mounds).

Each object keeps the blocking tiles it explains (``ObjectSpec.tiles``), and :func:`_cover_tiles` makes
the collidable boxes equal those tiles, because the 3D client collides with shapes' bounding boxes and the
server with the 2D tiles: every kind in :data:`FITTED_KINDS` is fitted exactly to a rectangle of its own
tiles (a house to its footprint; houses take their trim within :data:`TRIM_REACH`), and the explained
tiles no box covers get low stone curbs fitted to rectangles of them (``Cover x,y``). Tiles of an object
that is dropped (the cap, a slope) are no longer explained: the terrain raises them.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from reborn_protocol import coords

from . import tilemap
from .tilemap import Window

#: The scene holds 1024 objects and the link 4096 ghosts shared with players: stop short of the scene cap.
MAX_DERIVED_OBJECTS = 900

#: Kinds in priority order: the cap keeps from the front.
KINDS = ("door", "sign", "chest", "house", "tree", "boulder", "bush", "vase", "wall", "blocker")

#: Tile types a 2D walker cannot enter: the reference client's rule, the cross-play bridge's
#: (``bridge.BLOCKING_TYPES``): type 4 and every type from 20 up.
BLOCKING_TYPES = frozenset({4} | set(range(20, 256)))
TYPE_WATER = 11
TYPE_LAVA = 12
#: Blocking tiles this close (Chebyshev) to water, lava or a missing segment are natural cliff.
SHORE = 4
#: A body of water smaller than this many tiles (a pond) only makes the tiles right at its edge cliff (SHORE_POND):
#: the masses round a pond are buildings and walls, and a four tile band of bare rock there read as a plateau.
POND_TILES = 200
SHORE_POND = 1
#: A blocking mass is a settlement only when at least this share of the ground around it (4-neighbours,
#: counting walkable ground, other unexplained blocking tiles and water; tiles an object took are left
#: out) is walkable, and at most HOUSE_MAX_CLIFF of the counted tiles are shore cliff.
HOUSE_MIN_OPEN = 0.55
HOUSE_MAX_CLIFF = 0.3
#: A door marker farther than this from every house (tiles, Chebyshev gap) is dropped; nearer ones move flush to the wall.
DOOR_ATTACH_TILES = 2
MIN_HOUSE = 3
#: A blocking tile along a house's edge (eaves, steps, trim) within this many tiles of it is part of the house.
TRIM_REACH = 2
MAX_HOUSE_SIDE = 12
NAME_MAX = 64
SIGN_LABEL_MAX = 40

#: Shapes (``assets_gen.SHAPES``) per kind; houses cycle through four.
HOUSE_SHAPES = ("house.3ds", "house2.3ds", "house3.3ds", "house4.3ds")
SHAPE = {"door": "marker.3ds", "sign": "sign.3ds", "chest": "chest.3ds", "tree": "tree.3ds",
         "boulder": "boulder.3ds", "bush": "bush.3ds", "vase": "blocker.3ds", "wall": "wall.3ds",
         "blocker": "curb.3ds"}

# Tile id patterns, (top-left, bottom-left, top-right, bottom-right): the reference client's order
# (pyreborn/liftobjects.py: the entries are (0,0), (0,1), (1,0), (1,1) as (dx, dy)).
#: LIFT_OBJECTS rows 0, 2, 3, 4 (TInitStatics.cpp:1517) and BUSH_OBJECTS row 1 (:1506), by kind.
PATTERNS: Dict[Tuple[int, int, int, int], str] = {
    (0x002, 0x012, 0x003, 0x013): "bush",
    (0x1a4, 0x1b4, 0x1a5, 0x1b5): "bush",
    (0x2ac, 0x2bc, 0x2ad, 0x2bd): "vase",
    (0x022, 0x032, 0x023, 0x033): "boulder",
    (0x3de, 0x3ee, 0x3df, 0x3ef): "boulder",
    (0x200, 0x210, 0x201, 0x211): "signboard",      # LIFT_OBJECTS row 1, the "sign" of LIFT_NAMES
}
#: Big tree stamps: (top-left id, columns, rows). The tileset sheet is 16 tiles wide, so a stamp's tile
#: at (dx, dy) is the top-left id + dx + 16 * dy; the second row's first two tiles and the third row's
#: first identify one. The classic sheet's green tree: columns 9..14 of the sheet, rows 0..9 (the last row is the roots).
TREE_STAMPS: Tuple[Tuple[int, int, int], ...] = ((0x009, 6, 10),)

#: A chest is two tiles square in the 2D client (pyReborn game/render_objects.py).
CHEST_TILES = (2, 2)


@dataclass(frozen=True)
class LinkFeature:
    x: int
    y: int
    width: int
    height: int
    dest: str
    dest_x: str
    dest_y: str


@dataclass(frozen=True)
class SignFeature:
    x: int
    y: int
    text: str


@dataclass(frozen=True)
class ChestFeature:
    x: int
    y: int


@dataclass
class Features:
    """Level features in world tiles (``level local + gmap cell * 64``)."""

    links: List[LinkFeature] = field(default_factory=list)
    signs: List[SignFeature] = field(default_factory=list)
    chests: List[ChestFeature] = field(default_factory=list)


@dataclass
class ObjectSpec:
    name: str
    kind: str
    shape: str
    x: float                        # 3D metres
    y: float
    z: float                        # above the ground at (x, y)
    scale: Tuple[float, float, float]
    angle: float = 0.0              # radians about +z
    footprint: Optional[Tuple[int, int, int, int]] = None      # world tiles (wx0, wy0, w, h), for the flatten
    #: The blocking world tiles this object explains (not written to the world file).
    tiles: Set[Tuple[int, int]] = field(default_factory=set)

    def as_dict(self) -> dict:
        # five places: a fitted box (_fit) ends on a tile edge, and 1 mm off it is a body stopped short or let in
        d = {"name": self.name, "shape": self.shape, "position": [round(self.x, 5), round(self.y, 5), self.z],
             "scale": [round(v, 5) for v in self.scale], "ground": True}
        if self.angle:
            d["rotation"] = [0, 0, 1, round(self.angle, 5)]
        return d


@dataclass
class Report:
    found: Dict[str, int] = field(default_factory=dict)
    kept: Dict[str, int] = field(default_factory=dict)
    sloped: Dict[str, int] = field(default_factory=dict)    # dropped for standing on a slope, by kind
    cells: Dict[str, int] = field(default_factory=dict)     # blocking tiles explained, by kind
    blocking: int = 0
    natural: int = 0
    unexplained: int = 0
    inland_cliff: int = 0                                   # blocking tiles of masses refused as settlements
    doors_dropped: int = 0                                  # door markers with no house within DOOR_ATTACH_TILES

    @property
    def dropped(self) -> Dict[str, int]:
        """Dropped for the cap (slope drops are in :attr:`sloped`)."""
        return {k: self.found.get(k, 0) - self.kept.get(k, 0) - self.sloped.get(k, 0)
                - (self.doors_dropped if k == "door" else 0) for k in self.found
                if self.found.get(k, 0) != self.kept.get(k, 0) + self.sloped.get(k, 0)
                + (self.doors_dropped if k == "door" else 0)}

    def lines(self) -> List[str]:
        out = ["objects: %d kept of %d found (cap %d)"
               % (sum(self.kept.values()), sum(self.found.values()), MAX_DERIVED_OBJECTS)]
        for k in KINDS:
            if k in self.found:
                out.append("  %-8s %4d kept  %4d dropped  %4d on slopes  %5d blocking tiles"
                           % (k, self.kept.get(k, 0), self.found[k] - self.kept.get(k, 0) - self.sloped.get(k, 0),
                              self.sloped.get(k, 0), self.cells.get(k, 0)))
        total = max(self.blocking, 1)
        out.append("blocking tiles %d: %d natural cliff (%.0f%%), %d unexplained (%.0f%%), rest in objects"
                   % (self.blocking, self.natural, 100.0 * self.natural / total, self.unexplained,
                      100.0 * self.unexplained / total))
        out.append("%d inland cliff tiles kept as terrain (masses with too little open ground), "
                   "%d door markers dropped (no house within %d tiles)"
                   % (self.inland_cliff, self.doors_dropped, DOOR_ATTACH_TILES))
        return out


@dataclass
class Recognised:
    objects: List[ObjectSpec]
    explained: Set[Tuple[int, int]]                  # world tiles taken by an object (kept or dropped)
    footprints: List[Tuple[int, int, int, int]]      # house footprints to flatten the ground under
    report: Report


# -- the tile arrays ----------------------------------------------------------------------------------


class _Grid:
    """Window tiles as ``ids[ty][tx]`` / ``kind[ty][tx]`` (tx, ty from the window's north-west tile); a
    tile of a segment the map does not have reads -1."""

    def __init__(self, window: Window, segments: dict) -> None:
        size = coords.LEVEL_SIZE
        self.window = window
        self.x0, self.y0 = window.gx0 * size, window.gy0 * size
        self.w, self.h = window.cols * size, window.rows * size
        self.ids = [[-1] * self.w for _ in range(self.h)]
        self.types = [[-1] * self.w for _ in range(self.h)]
        for (gx, gy), seg in segments.items():
            if not window.contains_segment(gx, gy):
                continue
            bx, by = (gx - window.gx0) * size, (gy - window.gy0) * size
            for ly in range(size):
                self.ids[by + ly][bx:bx + size] = list(seg.ids[ly * size:(ly + 1) * size])
                self.types[by + ly][bx:bx + size] = list(seg.types[ly * size:(ly + 1) * size])
        self.block = [[t in BLOCKING_TYPES for t in row] for row in self.types]

    def inside(self, tx: int, ty: int) -> bool:
        return 0 <= tx < self.w and 0 <= ty < self.h

    def world(self, tx: int, ty: int) -> Tuple[int, int]:
        return (tx + self.x0, ty + self.y0)

    def to_tile(self, wx: int, wy: int) -> Tuple[int, int]:
        return (wx - self.x0, wy - self.y0)

    def point3d(self, tx: float, ty: float) -> Tuple[float, float]:
        """3D (x, y) of a point given in window tile units."""
        return tilemap.world_to_3d(self.window, tx + self.x0, ty + self.y0)

    def shore(self, limit: int) -> List[List[bool]]:
        """True where the Chebyshev distance to the sea (water or lava that is not a pond, or a missing tile)
        is at most ``limit``, or to a pond (see :meth:`_ponds`) at most SHORE_POND. Two passes, OR-ed, so a
        pond's short reach never cuts the sea's spread short."""
        pond = self._ponds()
        sea_src, pond_src = [], []
        for ty in range(self.h):
            for tx in range(self.w):
                t = self.types[ty][tx]
                if t in (TYPE_WATER, TYPE_LAVA):
                    (pond_src if (tx, ty) in pond else sea_src).append((tx, ty))
                elif t == -1:
                    sea_src.append((tx, ty))
        near = self._spread(sea_src, limit)
        for ty, row in enumerate(self._spread(pond_src, min(limit, SHORE_POND))):
            for tx, v in enumerate(row):
                if v:
                    near[ty][tx] = True
        return near

    def _spread(self, sources: List[Tuple[int, int]], limit: int) -> List[List[bool]]:
        dist = [[-1] * self.w for _ in range(self.h)]
        queue = deque()
        for tx, ty in sources:
            dist[ty][tx] = 0
            queue.append((tx, ty))
        while queue:
            tx, ty = queue.popleft()
            d = dist[ty][tx]
            if d >= limit:
                continue
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    nx, ny = tx + dx, ty + dy
                    if 0 <= nx < self.w and 0 <= ny < self.h and dist[ny][nx] < 0:
                        dist[ny][nx] = d + 1
                        queue.append((nx, ny))
        return [[d >= 0 for d in row] for row in dist]

    def _ponds(self) -> Set[Tuple[int, int]]:
        """Water tiles of the bodies (8-connected) smaller than POND_TILES that do not touch the window's
        border: water that reaches the border goes on past the window and is sea whatever its size."""
        seen: Set[Tuple[int, int]] = set()
        out: Set[Tuple[int, int]] = set()
        for ty in range(self.h):
            for tx in range(self.w):
                if self.types[ty][tx] not in (TYPE_WATER, TYPE_LAVA) or (tx, ty) in seen:
                    continue
                body, stack = [], [(tx, ty)]
                seen.add((tx, ty))
                while stack:
                    x, y = stack.pop()
                    body.append((x, y))
                    for dy in (-1, 0, 1):
                        for dx in (-1, 0, 1):
                            n = (x + dx, y + dy)
                            if self.inside(*n) and n not in seen and self.types[n[1]][n[0]] in (TYPE_WATER, TYPE_LAVA):
                                seen.add(n)
                                stack.append(n)
                edge = any(x in (0, self.w - 1) or y in (0, self.h - 1) for x, y in body)
                if len(body) < POND_TILES and not edge:
                    out.update(body)
        return out


# -- slopes ---------------------------------------------------------------------------------------------------

#: Half extents (x, y) in metres of the shapes at scale 1, to test the ground under an object.
HALF_EXTENT = {"door": (0.5, 0.5), "sign": (0.5, 0.15), "chest": (0.55, 0.4), "boulder": (0.8, 0.8),
               "bush": (0.65, 0.65), "vase": (0.5, 0.45), "wall": (2.0, 0.3), "blocker": (0.5, 0.5)}
#: Kinds that are never dropped for a slope: houses stand on flattened ground, a tree is one trunk.
SLOPE_EXEMPT = ("house", "tree")
#: A small object is dropped when the ground under its extent differs by more than this (metres): it
#: would float at one end or sink at the other. It stands in the natural slope band at a cliff.
MAX_SLOPE_SPREAD = 0.35


def drop_sloped(objects: List[ObjectSpec], ground, report: Report) -> List[ObjectSpec]:
    """``objects`` without the small ones whose footprint straddles a slope; ``ground(x, y)`` is the
    derived terrain height. The report keeps the counts."""
    kept = []
    for o in objects:
        ext = HALF_EXTENT.get(o.kind)
        if o.kind in SLOPE_EXEMPT or ext is None:
            kept.append(o)
            continue
        c, s = math.cos(o.angle), math.sin(o.angle)
        rx, ry = ext[0] * o.scale[0], ext[1] * o.scale[1]
        heights = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                lx, ly = dx * rx, dy * ry
                heights.append(ground(o.x + lx * c - ly * s, o.y + lx * s + ly * c))
        if max(heights) - min(heights) > MAX_SLOPE_SPREAD:
            report.sloped[o.kind] = report.sloped.get(o.kind, 0) + 1
            report.kept[o.kind] = report.kept.get(o.kind, 0) - 1
        else:
            kept.append(o)
    return kept


# -- helpers --------------------------------------------------------------------------------------------


def _hash2(a: int, b: int) -> int:
    n = (a * 374761393 + b * 668265263) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    return n ^ (n >> 16)


def sign_label(text: str) -> str:
    """A sign's first line as a plain label: text up to the first line break (``#b`` or a newline),
    printable ASCII only (anything else becomes ``?``), spaces collapsed, at most 40 characters."""
    first = str(text).replace("\r", "\n").split("\n", 1)[0].split("#b", 1)[0]
    clean = "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in first)
    clean = " ".join(clean.split())
    if len(clean) > SIGN_LABEL_MAX:
        clean = clean[:SIGN_LABEL_MAX - 3].rstrip() + "..."
    return clean


def is_seam_link(link: LinkFeature) -> bool:
    """A link between two levels of one map: the destination position is ``playerx`` / ``playery`` (the
    player keeps their own coordinate), and the rectangle spans a level's edge."""
    return link.dest_x.lower().startswith("player") or link.dest_y.lower().startswith("player")


def _largest_rect(mask: List[List[bool]], min_side: int) -> Optional[Tuple[int, int, int, int]]:
    """The largest rectangle (x0, y0, w, h) of True cells with both sides at least ``min_side``; ties
    go to the smaller y0 then x0. A histogram stack per row finds every maximal rectangle."""
    rows = len(mask)
    cols = len(mask[0]) if rows else 0
    heights = [0] * cols
    best: Optional[Tuple[int, int, int, int]] = None
    best_key = (0, 0, 0)

    def consider(x0: int, bottom: int, w: int, h: int) -> None:
        nonlocal best, best_key
        if w < min_side or h < min_side:
            return
        y0 = bottom - h + 1
        key = (w * h, -y0, -x0)
        if key > best_key:
            best_key, best = key, (x0, y0, w, h)

    for j in range(rows):
        row = mask[j]
        for i in range(cols):
            heights[i] = heights[i] + 1 if row[i] else 0
        stack: List[Tuple[int, int]] = []
        for i in range(cols + 1):
            h = heights[i] if i < cols else 0
            start = i
            while stack and stack[-1][1] >= h:
                s, sh = stack.pop()
                consider(s, j, i - s, sh)
                start = s
            stack.append((start, h))
    return best


def _split_even(length: int, limit: int) -> List[Tuple[int, int]]:
    """(offset, size) pieces of ``length`` cut into the fewest equal-ish parts of at most ``limit``."""
    n = max(1, -(-length // limit))
    out = []
    for k in range(n):
        a, b = length * k // n, length * (k + 1) // n
        out.append((a, b - a))
    return out


def _components(cells: Iterable[Tuple[int, int]]) -> List[List[Tuple[int, int]]]:
    """Four-connected groups, each sorted, ordered by their first cell (row-major)."""
    todo = set(cells)
    out = []
    for start in sorted(todo, key=lambda c: (c[1], c[0])):
        if start not in todo:
            continue
        todo.discard(start)
        stack, group = [start], []
        while stack:
            x, y = stack.pop()
            group.append((x, y))
            for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if n in todo:
                    todo.discard(n)
                    stack.append(n)
        out.append(sorted(group, key=lambda c: (c[1], c[0])))
    return out


# -- recognition ------------------------------------------------------------------------------------------


class _Collector:
    def __init__(self, grid: _Grid) -> None:
        self.grid = grid
        self.items: Dict[str, List[ObjectSpec]] = {k: [] for k in KINDS}
        self.explained: Set[Tuple[int, int]] = set()
        self.cells: Dict[str, int] = {k: 0 for k in KINDS}
        self.names: Set[str] = set()
        self.footprints: List[Tuple[int, int, int, int]] = []

    def name(self, base: str) -> str:
        base = base[:NAME_MAX]
        name, n = base, 1
        while name.lower() in self.names:
            n += 1
            suffix = " (%d)" % n
            name = base[:NAME_MAX - len(suffix)] + suffix
        self.names.add(name.lower())
        return name

    def take(self, kind: str, tiles: Iterable[Tuple[int, int]], owner: Optional[ObjectSpec] = None) -> None:
        """Mark the blocking ``tiles`` explained by ``kind``; with ``owner``, that object's own tiles."""
        g = self.grid
        for tx, ty in tiles:
            if g.inside(tx, ty) and g.block[ty][tx]:
                self.explained.add((tx, ty))
                self.cells[kind] += 1
                if owner is not None:
                    owner.tiles.add(g.world(tx, ty))

    def add(self, kind: str, name: str, centre: Tuple[float, float], scale: Tuple[float, float, float],
            shape: Optional[str] = None, z: float = 0.0, angle: float = 0.0,
            footprint: Optional[Tuple[int, int, int, int]] = None) -> ObjectSpec:
        x, y = self.grid.point3d(*centre)
        spec = ObjectSpec(self.name(name), kind, shape or SHAPE[kind], x, y, z, scale, angle, footprint)
        self.items[kind].append(spec)
        return spec


def recognise(window: Window, segments: dict, features: Optional[Features] = None,
              start: Optional[Tuple[int, int, float, float]] = None,
              cap: int = MAX_DERIVED_OBJECTS) -> Recognised:
    grid = _Grid(window, segments)
    feats = features or Features()
    col = _Collector(grid)
    claimed: Set[Tuple[int, int]] = set()

    def free(cells: Iterable[Tuple[int, int]]) -> bool:
        return all(c not in claimed for c in cells)

    def claim(cells: Iterable[Tuple[int, int]]) -> None:
        claimed.update(cells)

    # 1-3: level features
    for link in feats.links:
        if is_seam_link(link) or link.width > 8 or link.height > 8:
            continue
        tx, ty = grid.to_tile(link.x, link.y)
        if not (0 <= tx < grid.w and 0 <= ty < grid.h):
            continue
        door = col.add("door", "Door %d,%d" % (link.x, link.y), (tx + link.width / 2.0, ty + link.height / 2.0),
                       (float(link.width), float(link.height), 1.0), z=0.03,
                       footprint=(link.x, link.y, link.width, link.height))
        # the doorway is not part of the building behind it: the house stops at the marker, which stays in view
        doorway = [(tx + dx, ty + dy) for dx in range(link.width) for dy in range(link.height)]
        claim(doorway)
        col.take("door", doorway, door)
    sign_boxes = []
    for sign in sorted(feats.signs, key=lambda s: (s.y, s.x)):
        tx, ty = grid.to_tile(sign.x, sign.y)
        if not (0 <= tx < grid.w and 0 <= ty < grid.h):
            continue
        label = sign_label(sign.text) or "Sign"
        cells = [(tx + dx, ty + dy) for dx in (0, 1) for dy in (0, 1)]
        sign_boxes.append((tx, ty))
        sign_obj = col.add("sign", "Sign: " + label, (tx + 1.0, ty + 0.5), (1.0, 1.0, 1.0))
        claim(cells)
        col.take("sign", cells, sign_obj)
    for chest in sorted(feats.chests, key=lambda c: (c.y, c.x)):
        tx, ty = grid.to_tile(chest.x, chest.y)
        if not (0 <= tx < grid.w and 0 <= ty < grid.h):
            continue
        cw, ch = CHEST_TILES
        cells = [(tx + dx, ty + dy) for dx in range(cw) for dy in range(ch)]
        chest_obj = col.add("chest", "Chest %d,%d" % (chest.x, chest.y), (tx + cw / 2.0, ty + ch / 2.0),
                            (1.0, 1.0, 1.0))
        claim(cells)
        col.take("chest", cells, chest_obj)

    # 5: trees. A stamp is found by the first two tiles of its SECOND row and the first of its third: the
    # first row is overwritten where one tree's roots meet the next row's top.
    ids = grid.ids
    for base, cols_, rows_ in TREE_STAMPS:
        for ty in range(1, grid.h - 1):
            row = ids[ty]
            for tx in range(grid.w - 1):
                if row[tx] != base + 16 or row[tx + 1] != base + 17 or ids[ty + 1][tx] != base + 32:
                    continue
                top = ty - 1
                cells = [(tx + dx, top + dy) for dx in range(cols_) for dy in range(rows_)
                         if grid.inside(tx + dx, top + dy)]
                own = [c for c in cells if grid.block[c[1]][c[0]] and c not in claimed]
                stamped = sum(1 for c in own if ids[c[1]][c[0]] == base + (c[0] - tx) + 16 * (c[1] - top))
                if stamped < cols_ * rows_ // 3:
                    continue
                wx, wy = grid.world(tx, top)
                tree = col.add("tree", "Tree %d,%d" % (wx, wy), (tx + cols_ / 2.0, top + rows_ / 2.0 - 1.0),
                               (1.5, 1.5, 1.2))
                claim(own)
                col.take("tree", own, tree)

    # 6: the 2x2 liftable patterns
    matches: List[Tuple[int, int, str]] = []
    for ty in range(grid.h - 1):
        for tx in range(grid.w - 1):
            q = (ids[ty][tx], ids[ty + 1][tx], ids[ty][tx + 1], ids[ty + 1][tx + 1])
            kind = PATTERNS.get(q)
            if kind is None:
                continue
            cells = [(tx, ty), (tx, ty + 1), (tx + 1, ty), (tx + 1, ty + 1)]
            if not free(cells) or not any(grid.block[y][x] for x, y in cells):
                continue
            claim(cells)
            matches.append((tx, ty, kind))
    matches.sort(key=lambda m: (m[1], m[0]))
    i = 0
    while i < len(matches):
        tx, ty, kind = matches[i]
        cells = [(tx + dx, ty + dy) for dx in (0, 1) for dy in (0, 1)]
        if kind == "signboard":
            i += 1
            if any(abs(tx - sx) <= 2 and abs(ty - sy) <= 2 for sx, sy in sign_boxes):
                col.take("sign", cells)
                continue
            board = col.add("sign", "Sign %d,%d" % grid.world(tx, ty), (tx + 1.0, ty + 1.0), (1.0, 1.0, 1.0))
            col.take("sign", cells, board)
            continue
        run = 1
        if kind == "bush":                      # a row of bushes is one stretched hedge
            while (i + run < len(matches) and run < 8 and matches[i + run][2] == "bush"
                   and matches[i + run][1] == ty and matches[i + run][0] == tx + 2 * run):
                run += 1
        wx, wy = grid.world(tx, ty)
        all_cells = [(tx + dx, ty + dy) for dx in range(2 * run) for dy in (0, 1)]
        if kind == "bush":
            found = col.add("bush", "Bush %d,%d" % (wx, wy), (tx + run, ty + 1.0), (1.5 * run, 1.5, 1.2))
        elif kind == "boulder":
            found = col.add("boulder", "Rock %d,%d" % (wx, wy), (tx + 1.0, ty + 1.0), (1.4, 1.4, 1.3))
        else:
            found = col.add("vase", "Vase %d,%d" % (wx, wy), (tx + 1.0, ty + 1.0), (1.0, 1.0, 1.0))
        col.take(kind, all_cells, found)
        i += run

    # natural cliffs: blocking tiles near the water that no object explained
    near_sea = grid.shore(SHORE)
    residue = set()
    cliff = set()
    natural = 0
    total_block = 0
    for ty in range(grid.h):
        brow = grid.block[ty]
        for tx in range(grid.w):
            if not brow[tx]:
                continue
            total_block += 1
            if (tx, ty) in col.explained or (tx, ty) in claimed:
                continue
            if near_sea[ty][tx]:
                natural += 1
                cliff.add((tx, ty))
            else:
                residue.add((tx, ty))

    # 4 and 7-8: buildings, then lines and small leftovers, from what is left. A mass with rock round
    # it instead of open ground is a ledge or a cave wall: terrain, not a house.
    inland_cliff = 0
    for comp in _components(residue):
        if not _is_settlement(grid, comp, cliff, col.explained, claimed):
            inland_cliff += len(comp)
            residue.difference_update(comp)
            continue
        _building_pass(grid, col, comp, cliff)

    # keep in priority order, nearest the start first within a kind, up to the cap
    if start is not None and window.contains_segment(start[0], start[1]):
        sx, sy = coords.local_to_world(start[2], start[3], start[0], start[1])
        ref = (sx - grid.x0, sy - grid.y0)
    else:
        ref = (grid.w / 2.0, grid.h / 2.0)
    centre_xy = grid.point3d(*ref)

    _cover_tiles(grid, col)
    report = Report(blocking=total_block, natural=natural, inland_cliff=inland_cliff)
    kept: List[ObjectSpec] = []
    for kind in KINDS:
        found = col.items[kind]
        if not found:
            continue
        report.found[kind] = len(found)
        if kind == "door":
            found = _attach_doors(grid, found, [h.footprint for h in col.items['house'] if h.footprint], report)
        order = sorted(found, key=lambda o: ((o.x - centre_xy[0]) ** 2 + (o.y - centre_xy[1]) ** 2, o.name))
        room = max(cap - len(kept), 0)
        take = order[:room]
        report.kept[kind] = len(take)
        report.cells[kind] = col.cells[kind]
        kept.extend(take)
    report.unexplained = sum(1 for c in residue if c not in col.explained)
    kept.sort(key=lambda o: (KINDS.index(o.kind), o.name))
    footprints = [o.footprint for o in kept if o.kind == "house" and o.footprint is not None]
    explained_world = {grid.world(tx, ty) for tx, ty in col.explained}
    kept_ids = {id(o) for o in kept}
    for kind in KINDS:
        for o in col.items[kind]:
            if id(o) not in kept_ids:
                explained_world -= o.tiles          # dropped for the cap: no object there, the terrain rises
    return Recognised(kept, explained_world, footprints, report)


# -- every blocking tile under collidable geometry ---------------------------------------------------------

#: Kinds whose shape is fitted to a rectangle of their own blocking tiles (_cover_tiles). Signs keep their board
#: (stretched over two tiles it would be a block) and doors are flat: their tiles get covers instead.
FITTED_KINDS = ("house", "tree", "boulder", "bush", "vase", "wall", "blocker", "chest")
COVER_SHAPE = "curb.3ds"
_SHAPE_BOUNDS: Dict[str, Tuple[Tuple[float, float, float], Tuple[float, float, float]]] = {}


def shape_bounds(shape: str) -> Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]]:
    """The bounding box of a generated shape (``assets_gen.SHAPES``) at scale 1, None for one it does not make."""
    hit = _SHAPE_BOUNDS.get(shape)
    if hit is None:
        from .assets_gen import SHAPES
        make = SHAPES.get(shape)
        if make is None:
            return None
        pts = [v for m in make().meshes for v in m.verts]
        if not pts:
            return None
        hit = _SHAPE_BOUNDS[shape] = (tuple(min(p[i] for p in pts) for i in range(3)),   # type: ignore[assignment]
                                      tuple(max(p[i] for p in pts) for i in range(3)))
    return hit


def _cover_tiles(grid: _Grid, col: _Collector) -> None:
    """Make collidable geometry match the blocking tiles exactly, because the 3D client collides with shapes'
    bounding boxes (pyReborn ``pyreborn3d/collide.py``) and the server with the 2D tiles: a box short of a
    blocking tile lets a 3D walker into it (and the server pulls it back), a box over a walkable tile stops it
    where a 2D walker goes (a doorway between two houses).

    Each fitted object (FITTED_KINDS) is scaled and placed so its shape's box is exactly a rectangle of its own
    blocking tiles: a house its footprint, the rest the largest rectangle of their tiles (a tree whose tiles are
    much longer one way first becomes a row of trees). Every blocking tile an object explains that its box does
    not cover (a house's trim, a doorway, a sign's tiles, a tree's ragged rows) is covered by a stone curb
    (COVER_SHAPE) fitted to a rectangle of such tiles, the fewest rectangles found largest first. So no box
    reaches past a blocking tile (to float precision) and every explained blocking tile is under one."""
    trees: List[ObjectSpec] = []
    for o in col.items["tree"]:
        trees.extend(_split_tree(grid, col, o))
    col.items["tree"] = trees
    rest: Set[Tuple[int, int]] = set()              # window tiles
    for kind in KINDS:
        for o in col.items[kind]:
            own = {grid.to_tile(*t) for t in o.tiles}
            if not own:
                continue
            rect = None
            if kind in FITTED_KINDS and shape_bounds(o.shape) is not None:
                rect = _window_rect(grid, o.footprint) if kind == "house" and o.footprint else _largest_in(own)
            if rect is not None:
                _fit(grid, o, rect)
                own -= {(rect[0] + i, rect[1] + j) for i in range(rect[2]) for j in range(rect[3])}
            rest |= own
    while rest:
        x0, y0, w, h = _largest_in(rest)
        cells = {(x0 + i, y0 + j) for i in range(w) for j in range(h)}
        rest -= cells
        wx, wy = grid.world(x0, y0)
        cover = col.add("blocker", "Cover %d,%d" % (wx, wy), (x0 + w / 2.0, y0 + h / 2.0), (1.0, 1.0, 1.0),
                        shape=COVER_SHAPE)
        cover.tiles = {grid.world(*c) for c in cells}
        _fit(grid, cover, (x0, y0, w, h))


def _largest_in(cells: Set[Tuple[int, int]]) -> Tuple[int, int, int, int]:
    """The largest rectangle (x0, y0, w, h) of ``cells`` (window tiles; one cell at least)."""
    xs = [c[0] for c in cells]
    ys = [c[1] for c in cells]
    bx, by = min(xs), min(ys)
    mask = [[False] * (max(xs) - bx + 1) for _ in range(max(ys) - by + 1)]
    for x, y in cells:
        mask[y - by][x - bx] = True
    r = _largest_rect(mask, 1)
    assert r is not None
    return (bx + r[0], by + r[1], r[2], r[3])


def _fit(grid: _Grid, o: ObjectSpec, rect: Tuple[int, int, int, int]) -> None:
    """Scale and place ``o`` so its shape's box (seen from above) is exactly ``rect`` (window tiles)."""
    lo, hi = shape_bounds(o.shape)          # type: ignore[misc]
    x0, y0, w, h = rect
    cx, cy = grid.point3d(x0 + w / 2.0, y0 + h / 2.0)
    turned = abs(math.sin(o.angle)) > 0.5            # walls along y are turned a quarter
    along_x, along_y = (h, w) if turned else (w, h)  # the rectangle's extent along the shape's own x and y
    sx = along_x / max(hi[0] - lo[0], 1e-6)
    sy = along_y / max(hi[1] - lo[1], 1e-6)
    ox, oy = sx * (lo[0] + hi[0]) / 2.0, sy * (lo[1] + hi[1]) / 2.0     # the box's middle off the shape origin
    if turned:                                       # the engine turns +x to -y and +y to +x a quarter round
        ox, oy = oy, -ox
    o.x, o.y = cx - ox, cy - oy
    o.scale = (sx, sy, o.scale[2])
    if o.kind == "house":
        o.footprint = grid.world(x0, y0) + (w, h)


def _window_rect(grid: _Grid, footprint: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    tx, ty = grid.to_tile(footprint[0], footprint[1])
    return (tx, ty, footprint[2], footprint[3])


def _tile_box(grid: _Grid, tiles: Iterable[Tuple[int, int]]) -> Tuple[int, int, int, int]:
    """(x0, y0, w, h) in window tiles of world ``tiles``."""
    pts = [grid.to_tile(*t) for t in tiles]
    x0, y0 = min(p[0] for p in pts), min(p[1] for p in pts)
    return (x0, y0, max(p[0] for p in pts) - x0 + 1, max(p[1] for p in pts) - y0 + 1)


def _split_tree(grid: _Grid, col: _Collector, tree: ObjectSpec) -> List[ObjectSpec]:
    if not tree.tiles:
        return [tree]
    x0, y0, w, h = _tile_box(grid, tree.tiles)
    long_, short = max(w, h), min(w, h)
    parts = max(1, int(round(long_ / max(short, 1))))
    if parts == 1:
        return [tree]
    out = []
    tiles = set(tree.tiles)
    for k, (off, size) in enumerate(_split_even(long_, -(-long_ // parts))):
        rect = (x0 + off, y0, size, h) if w >= h else (x0, y0 + off, w, size)
        own = {t for t in tiles if _gap(rect, grid.to_tile(*t)) == 0}
        if not own:
            continue
        part = tree if k == 0 else ObjectSpec(col.name(tree.name + "/%d" % k), "tree", tree.shape, tree.x, tree.y,
                                              tree.z, tree.scale, tree.angle)
        part.tiles = own
        out.append(part)
    return out


def _is_settlement(grid: _Grid, comp: Sequence[Tuple[int, int]], cliff: Set[Tuple[int, int]],
                   explained: Set[Tuple[int, int]], claimed: Set[Tuple[int, int]]) -> bool:
    """Whether the blocking mass ``comp`` has open ground along its outline (see HOUSE_MIN_OPEN).

    The outline is the set of 4-neighbours outside the mass. Walkable tiles count as open; shore
    cliff tiles, other blocking tiles no object took, water, lava and missing segments count as
    closed (tiles past the window edge count for neither); tiles an object took (a tree against a wall, a doorway) are left out of both sides."""
    cells = set(comp)
    seen: Set[Tuple[int, int]] = set()
    opened = closed = cliffs = 0
    for x, y in comp:
        for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if n in cells or n in seen:
                continue
            seen.add(n)
            if n in explained or n in claimed:
                continue
            if not grid.inside(*n):
                continue                                # past the window edge: unknown, counts for neither
            t = grid.types[n[1]][n[0]]
            if t in BLOCKING_TYPES or t in (TYPE_WATER, TYPE_LAVA) or t == -1:
                closed += 1
                if n in cliff:
                    cliffs += 1
            else:
                opened += 1
    counted = opened + closed
    if counted == 0:
        return True
    return opened / counted >= HOUSE_MIN_OPEN and cliffs / counted <= HOUSE_MAX_CLIFF


def _hugs_cliff(grid: _Grid, rect: Tuple[int, int, int, int], cliff: Set[Tuple[int, int]]) -> bool:
    """Whether the ring of tiles around ``rect`` (diagonals included) is shore cliff, water or a missing
    segment on at least HOUSE_MAX_CLIFF of the tiles that are walkable or one of those: a mass pressed
    against the plateau is a ledge, not a house. Tiles past the window edge count for neither."""
    x0, y0, w, h = rect
    opened = closed = 0
    for y in range(y0 - 1, y0 + h + 1):
        for x in range(x0 - 1, x0 + w + 1):
            if x0 <= x < x0 + w and y0 <= y < y0 + h:
                continue
            if not grid.inside(x, y):
                continue                                # past the window edge: unknown, counts for neither
            t = grid.types[y][x]
            if (x, y) in cliff or t in (TYPE_WATER, TYPE_LAVA) or t == -1:
                closed += 1
            elif t not in BLOCKING_TYPES:
                opened += 1
    return closed > 0 and closed / (closed + opened) >= HOUSE_MAX_CLIFF


def _attach_doors(grid: _Grid, doors: List[ObjectSpec], houses: Sequence[Tuple[int, int, int, int]],
                  report: Report) -> List[ObjectSpec]:
    """Doors within DOOR_ATTACH_TILES of a house, moved flush against its nearest wall; the rest are dropped."""
    kept: List[ObjectSpec] = []
    for d in doors:
        dx, dy, dw, dh = d.footprint  # type: ignore[misc]
        best = None
        for hx, hy, hw, hh in houses:
            gx = max(hx - (dx + dw), dx - (hx + hw), 0)
            gy = max(hy - (dy + dh), dy - (hy + hh), 0)
            gap = max(gx, gy)
            if gap <= DOOR_ATTACH_TILES and (best is None or (gap, gx + gy) < best[0]):
                best = ((gap, gx + gy), (hx, hy, hw, hh))
        if best is None:
            report.doors_dropped += 1
            continue
        hx, hy, hw, hh = best[1]
        nx, ny = dx, dy
        if dx + dw < hx:                  # west of the house: flush against its west wall
            nx = hx - dw
        elif dx >= hx + hw:
            nx = hx + hw
        if dy + dh < hy:
            ny = hy - dh
        elif dy >= hy + hh:
            ny = hy + hh
        if (nx, ny) != (dx, dy):
            tx, ty = grid.to_tile(nx, ny)
            d.x, d.y = grid.point3d(tx + dw / 2.0, ty + dh / 2.0)
            d.footprint = (nx, ny, dw, dh)
        kept.append(d)
    return kept


def _gap(rect: Tuple[int, int, int, int], tile: Tuple[int, int]) -> int:
    x0, y0, w, h = rect
    return max(x0 - tile[0], tile[0] - (x0 + w - 1), y0 - tile[1], tile[1] - (y0 + h - 1), 0)


def _nearest_house(houses: Sequence[Tuple[Tuple[int, int, int, int], ObjectSpec]],
                   tile: Tuple[int, int]) -> Optional[Tuple[int, ObjectSpec]]:
    """(gap in tiles, house) of the house nearest ``tile`` (rectangles in window tiles), None without one."""
    best = min(houses, key=lambda hr: _gap(hr[0], tile), default=None)
    return (_gap(best[0], tile), best[1]) if best is not None else None


def _touches(piece: Sequence[Tuple[int, int]], rect: Tuple[int, int, int, int]) -> bool:
    """True when a tile of ``piece`` lies within one tile of the rectangle (diagonals included)."""
    x0, y0, w, h = rect
    return any(x0 - 1 <= x <= x0 + w and y0 - 1 <= y <= y0 + h for x, y in piece)


def _building_pass(grid: _Grid, col: _Collector, comp: List[Tuple[int, int]],
                   cliff: Set[Tuple[int, int]]) -> None:
    xs = [c[0] for c in comp]
    ys = [c[1] for c in comp]
    bx0, by0 = min(xs), min(ys)
    bw, bh = max(xs) - bx0 + 1, max(ys) - by0 + 1
    mask = [[False] * bw for _ in range(bh)]
    for x, y in comp:
        mask[y - by0][x - bx0] = True
    guard = 0
    rects: List[Tuple[int, int, int, int]] = []         # in window tiles
    houses: List[Tuple[Tuple[int, int, int, int], ObjectSpec]] = []      # (window tile rect, house)
    while guard < 400:
        guard += 1
        rect = _largest_rect(mask, MIN_HOUSE)
        if rect is None:
            break
        x0, y0, w, h = rect
        for j in range(y0, y0 + h):
            for i in range(x0, x0 + w):
                mask[j][i] = False
        if _hugs_cliff(grid, (bx0 + x0, by0 + y0, w, h), cliff):
            continue                                    # a ledge on the cliff: it stays terrain
        rects.append((bx0 + x0, by0 + y0, w, h))
        for ox, pw in _split_even(w, MAX_HOUSE_SIDE):
            for oy, ph in _split_even(h, MAX_HOUSE_SIDE):
                tx, ty = bx0 + x0 + ox, by0 + y0 + oy
                wx, wy = grid.world(tx, ty)
                shape = HOUSE_SHAPES[_hash2(wx, wy) % len(HOUSE_SHAPES)]
                side = min(pw, ph)
                sz = min(max(0.5 + side / 8.0, 0.9), 1.7)
                house = col.add("house", "House %d,%d" % (wx, wy), (tx + pw / 2.0, ty + ph / 2.0),
                                (pw / 6.0, ph / 5.0, sz), shape=shape, footprint=(wx, wy, pw, ph))
                col.take("house", [(tx + i, ty + j) for i in range(pw) for j in range(ph)], house)
                houses.append(((tx, ty, pw, ph), house))
    left = [(bx0 + i, by0 + j) for j in range(bh) for i in range(bw) if mask[j][i]]

    def wall_run(x0: int, y0: int, w: int, h: int) -> None:
        """Wall pieces along a straight run of tiles (the longer side), at most 8 tiles each."""
        wx, wy = grid.world(x0, y0)
        thin, long_ = min(w, h), max(w, h)
        along_x = w >= h
        for k, (off, size) in enumerate(_split_even(long_, 8)):
            if along_x:
                centre = (x0 + off + size / 2.0, y0 + h / 2.0)
                tiles = [(x0 + off + i, y0 + j) for i in range(size) for j in range(h)]
                angle = 0.0
            else:
                centre = (x0 + w / 2.0, y0 + off + size / 2.0)
                tiles = [(x0 + i, y0 + off + j) for i in range(w) for j in range(size)]
                angle = math.pi / 2
            wall = col.add("wall", "Wall %d,%d/%d" % (wx, wy, k), centre, (size / 4.0, thin * 1.25, 1.2),
                           angle=angle)
            col.take("wall", tiles, wall)

    for piece in _components(left):
        px = [c[0] for c in piece]
        py = [c[1] for c in piece]
        x0, y0 = min(px), min(py)
        w, h = max(px) - x0 + 1, max(py) - y0 + 1
        thin, long_ = min(w, h), max(w, h)
        if (thin <= 2 or len(piece) <= 24) and any(_touches(piece, r) for r in rects):
            # eaves, steps and trim along a building's edge: part of that building (a tile within TRIM_REACH
            # of a house goes to the nearest one and is covered with it: _cover_tiles); what lies farther along
            # the piece is a leftover like any other
            rest = []
            for tile in piece:
                near = _nearest_house(houses, tile)
                if near is not None and near[0] <= TRIM_REACH:
                    col.take("house", [tile], near[1])
                else:
                    rest.append(tile)
            if not rest:
                continue
            piece = rest
            px = [c[0] for c in piece]
            py = [c[1] for c in piece]
            x0, y0 = min(px), min(py)
            w, h = max(px) - x0 + 1, max(py) - y0 + 1
            thin, long_ = min(w, h), max(w, h)
        if thin <= 2 and long_ >= 3 and len(piece) >= 0.4 * w * h:
            wall_run(x0, y0, w, h)
            continue
        cells = set(piece)
        if len(piece) >= 3 and not any(all((x + dx, y + dy) in cells for dx in (-1, 0, 1) for dy in (-1, 0, 1))
                                       for x, y in piece):
            # a ragged line (a fence ring, a dotted hedge): straight runs of three tiles or more are
            # walls, merged when two neighbouring rows or columns have the same span
            for horizontal in (True, False):
                for rx, ry, rw, rh in _runs(cells, horizontal):
                    wall_run(rx, ry, rw, rh)
                    cells.difference_update((rx + i, ry + j) for i in range(rw) for j in range(rh))
        if not cells:
            continue
        # irregular or small: one curb per 3 x 3 block that holds at least three leftover tiles
        cx_min, cy_min = min(c[0] for c in cells), min(c[1] for c in cells)
        cx_max, cy_max = max(c[0] for c in cells), max(c[1] for c in cells)
        for by in range(cy_min, cy_max + 1, 3):
            for bxx in range(cx_min, cx_max + 1, 3):
                inside = [(x, y) for x, y in cells if bxx <= x < bxx + 3 and by <= y < by + 3]
                if len(inside) < (1 if len(cells) <= 3 else 3):
                    continue
                ix = [c[0] for c in inside]
                iy = [c[1] for c in inside]
                cx0, cy0 = min(ix), min(iy)
                cw, ch = max(ix) - cx0 + 1, max(iy) - cy0 + 1
                kx, ky = grid.world(cx0, cy0)
                post = col.add("blocker", "Block %d,%d" % (kx, ky), (cx0 + cw / 2.0, cy0 + ch / 2.0),
                               (max(cw * 0.9, 1.0), max(ch * 0.9, 1.0), 1.0))
                col.take("blocker", inside, post)


def _runs(cells: Set[Tuple[int, int]], horizontal: bool) -> List[Tuple[int, int, int, int]]:
    """Straight runs of at least three tiles (x0, y0, w, h), maximal along the chosen axis; runs of the
    same span in consecutive lines merge into one block at most two tiles thick."""
    lines: Dict[int, List[int]] = {}
    for x, y in cells:
        a, b = (y, x) if horizontal else (x, y)
        lines.setdefault(a, []).append(b)
    spans: List[Tuple[int, int, int]] = []              # (line, start, length)
    for a, bs in lines.items():
        bs.sort()
        start = prev = bs[0]
        for v in bs[1:] + [None]:  # type: ignore[list-item]
            if v is not None and v == prev + 1:
                prev = v
                continue
            if prev - start + 1 >= 3:
                spans.append((a, start, prev - start + 1))
            if v is not None:
                start = prev = v
    spans.sort(key=lambda t: (t[1], t[2], t[0]))
    out: List[Tuple[int, int, int, int]] = []
    i = 0
    while i < len(spans):
        a, start, length = spans[i]
        thick = 1
        while (thick < 2 and i + thick < len(spans) and spans[i + thick][1:] == (start, length)
               and spans[i + thick][0] == a + thick):
            thick += 1
        out.append((start, a, length, thick) if horizontal else (a, start, thick, length))
        i += thick
    return out
