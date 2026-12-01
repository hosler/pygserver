"""The coordinate contract between the 2D gmap and the 3D world (pure functions, no I/O).

One tile is one metre, so a terrain of 256 x 256 squares of 1 m (``squaresize`` 1) holds exactly
a *window* of 4 x 4 gmap segments (:class:`Window`; a smaller window leaves the rest of the
terrain as a flat border). The window's centre is the 3D origin, so its tiles span -128..+128 on
both axes.

Axes. 2D tile coordinates are world tiles (``reborn_protocol.coords``: local + grid * 64, x east,
y SOUTH). The 3D side is x east, y NORTH, z up. :data:`Y_SIGN` is the one place that says so::

    x3d = wx - ox            y3d = Y_SIGN * (wy - oy)        (Y_SIGN = -1)

Evidence for -1, so that a level's north edge is where a player expects in both views:

* ``pyReborn/pyreborn3d/render/space.py`` (the 3D client): "Z is up, +y is north, +x is east";
  camera yaw 0 looks along +y.
* ``pyReborn/pyreborn3d/render/terrain_mesh.py``: heights are indexed ``[row][column]`` with the
  row running along +y (``height_window`` builds the grid rows from chunk index ``cy``).
* ``config3d.py`` (this server): "Grid square (i, j) is at world x = (i - 128) * squaresize,
  y = (j - 128) * squaresize" and ``ground_height`` reads ``heights[j][i]``: the row index j is +y.
* The 2D side: a segment's row 0 is its NORTH edge and y grows southwards (the gmap grid puts
  smaller ``gy`` north). So the northmost 2D row must land on the largest 3D y: the flip.

A tile (wx, wy) is the unit square ``[wx, wx+1] x [wy, wy+1]`` in 2D and, after the flip, the
terrain cell with lower corner ``(wx - ox, oy - wy - 1)``; :func:`tile_cell` gives its column and
row in the grid. The grid has 256 sample points per axis (the world file holds no 257th), so the
far (east and north) row of cells reuses the last sample.

Inverse and quantisation: the 2D wire resolves 1/16 tile, so a 3D position is brought to
``floor(v * 16 + 0.5) / 16`` (:func:`quantise`) before it is a 2D position. Every value that is a
multiple of 1/16 maps both ways exactly (the segment size and the origin are powers of two times
small integers, so the float arithmetic is exact in the range involved).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Tuple

from reborn_protocol import coords

#: -1: 2D south (larger wy) is 3D -y. See the module docstring for the evidence.
Y_SIGN = -1

METRES_PER_TILE = 1.0
GRID_SQUARES = 256
GRID_HALF = GRID_SQUARES // 2
SEGMENTS_PER_AXIS = GRID_SQUARES // coords.LEVEL_SIZE      # 4
#: The 2D wire's resolution: positions are multiples of 1/16 tile.
QUANTUM = 16


class WindowError(ValueError):
    """A window option that cannot be used."""


@dataclass(frozen=True)
class Window:
    """``cols`` x ``rows`` gmap segments (each 1..4) from cell (``gx0``, ``gy0``), centred on the origin."""

    gx0: int
    gy0: int
    cols: int = SEGMENTS_PER_AXIS
    rows: int = SEGMENTS_PER_AXIS

    def __post_init__(self) -> None:
        if not (1 <= self.cols <= SEGMENTS_PER_AXIS and 1 <= self.rows <= SEGMENTS_PER_AXIS):
            raise WindowError("a window is 1..%d segments on each side" % SEGMENTS_PER_AXIS)

    @property
    def origin(self) -> Tuple[float, float]:
        """World tile (ox, oy) of the window's centre: the 3D origin."""
        return ((self.gx0 + self.cols / 2) * coords.LEVEL_SIZE, (self.gy0 + self.rows / 2) * coords.LEVEL_SIZE)

    def contains_segment(self, gx: int, gy: int) -> bool:
        return self.gx0 <= gx < self.gx0 + self.cols and self.gy0 <= gy < self.gy0 + self.rows

    def segments(self):
        """The (gx, gy) cells in row-major order, north row first."""
        return [(gx, gy) for gy in range(self.gy0, self.gy0 + self.rows)
                for gx in range(self.gx0, self.gx0 + self.cols)]

    def spec(self) -> str:
        return "%d,%d,%d,%d" % (self.gx0, self.gy0, self.cols, self.rows)


def parse_window(text: str) -> Window:
    """``gx0,gy0`` or ``gx0,gy0,cols,rows`` (cols and rows default to 4)."""
    parts = [p.strip() for p in str(text).split(",")]
    if len(parts) not in (2, 4):
        raise WindowError("world3dwindow must be gx0,gy0 or gx0,gy0,cols,rows")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        raise WindowError("world3dwindow holds integers") from None
    if any(abs(n) > 1_000_000 for n in nums):
        raise WindowError("world3dwindow is out of range")
    return Window(*nums)


def default_window(map_cols: int, map_rows: int, seg_x: Optional[int], seg_y: Optional[int]) -> Window:
    """The window for a map of ``map_cols`` x ``map_rows`` segments: all of it when it fits in 4 x 4,
    else 4 x 4 with the start segment second from the west and north edge of the window (as near
    the middle as an even count allows), kept inside the map. No start segment: the map's middle."""
    cols, rows = min(map_cols, SEGMENTS_PER_AXIS), min(map_rows, SEGMENTS_PER_AXIS)
    if seg_x is None or seg_y is None:
        seg_x, seg_y = map_cols // 2, map_rows // 2
    gx0 = min(max(seg_x - (cols - 1) // 2, 0), map_cols - cols)
    gy0 = min(max(seg_y - (rows - 1) // 2, 0), map_rows - rows)
    return Window(gx0, gy0, cols, rows)


def quantise(v: float) -> float:
    """``floor(v * 16 + 0.5) / 16``: the nearest 1/16 (halves round up)."""
    return math.floor(v * QUANTUM + 0.5) / QUANTUM


def world_to_3d(window: Window, wx: float, wy: float) -> Tuple[float, float]:
    """2D world tile position to 3D (x, y) metres."""
    ox, oy = window.origin
    return (wx - ox, Y_SIGN * (wy - oy))


def to_world(window: Window, x: float, y: float, extent: Optional[Tuple[int, int]] = None) -> Tuple[float, float]:
    """3D (x, y) to a 2D world tile position on the 1/16 grid; with ``extent`` (the gmap's size in tiles)
    clamped to ``[0, extent)``, the last position being the last 1/16 inside the map."""
    ox, oy = window.origin
    wx, wy = quantise(x + ox), quantise(oy + y / Y_SIGN)
    if extent is not None:
        last = 1.0 / QUANTUM
        wx = min(max(wx, 0.0), extent[0] - last)
        wy = min(max(wy, 0.0), extent[1] - last)
    return (wx, wy)


def local_to_3d(window: Window, local_x: float, local_y: float, gx: int, gy: int) -> Tuple[float, float]:
    """A level-local position in segment (gx, gy) to 3D (x, y)."""
    return world_to_3d(window, *coords.local_to_world(local_x, local_y, gx, gy))


def tile_cell(window: Window, wx: int, wy: int) -> Tuple[int, int]:
    """(column, row) of the terrain cell holding world tile (wx, wy); may lie outside 0..255."""
    ox, oy = window.origin
    return (int(wx - ox) + GRID_HALF, int(oy - wy) - 1 + GRID_HALF)


def cell_tile(window: Window, ci: int, cj: int) -> Tuple[int, int]:
    """The world tile that terrain cell (ci, cj) shows (inverse of :func:`tile_cell`)."""
    ox, oy = window.origin
    return (int(ox) + ci - GRID_HALF, int(oy) - cj - 1 + GRID_HALF)


def parse_source(text: str) -> Tuple[str, str]:
    """``world3dsource``: ``("file", "")``, ``("gmap", name)`` or ``("level", name)``; raises WindowError."""
    raw = str(text or "file").strip()
    kind, _, name = raw.partition(":")
    kind = kind.strip().lower()
    name = name.strip()
    if kind == "file" and not name:
        return ("file", "")
    if kind in ("gmap", "level") and name and "/" not in name and "\\" not in name and not name.startswith("."):
        return (kind, name)
    raise WindowError("world3dsource must be file, gmap:<name> or level:<name>, not %r" % raw[:60])
