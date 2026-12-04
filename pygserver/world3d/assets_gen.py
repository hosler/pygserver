"""Original, deterministic content for a 3D world: seamless textures, a sky set and a few shapes.

Standard library only. Everything here is made from code and a seed, so nothing third-party is
shipped. :func:`build_assets` returns ``{file name: bytes}`` and the same seed always gives the
same bytes; :func:`write_assets` puts them in one folder.

* Textures are 128 pixel squares (256 for the terrain ones and the sky faces) written as 8-bit RGB PNG by a minimal
  encoder (:func:`encode_png`). They tile: every noise layer wraps at the texture edge.
* Shapes are ``.3ds`` files written by :class:`Model3ds`: one object per material, vertices in
  metres with the base of the shape at z = 0 and its centre at x = y = 0, faces wound
  counter-clockwise seen from outside, texture coordinates counted in repeats (v from the bottom
  of the image, as the format has it). A material names its texture file with the extension, the
  way a shape made by an artist does; the client asks for the bare lower-cased stem.
* The figure faces +y, the direction the 3D client treats as forward.

Sky: the four side faces show the upper half of their image above the horizon (the horizon is the
middle row) and the top face shows the zenith, so the sides are cut from one wrapped cloud strip
and every face meets its neighbours with no seam.
"""
from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

TEXTURE_SIZE = 128
#: Terrain textures are 256 pixels square: the 3D client falls back to its default texture for any other size.
TERRAIN_TEXTURE_SIZE = 256
TERRAIN_TEXTURES = ("grass", "sand", "rock", "dirt", "stone")
SKY_SIZE = 256

Color = Tuple[float, float, float]


# -- PNG writer ------------------------------------------------------------------------------


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def encode_png(width: int, height: int, rgb: bytes) -> bytes:
    """An 8-bit RGB, non-interlaced PNG from ``rgb`` (``width * height * 3`` bytes, top row first).

    Rows use the Sub filter, which is smaller than none for smooth content and is a pure function
    of the pixels, so the output is the same on every run.
    """
    if width < 1 or height < 1 or len(rgb) != width * height * 3:
        raise ValueError("pixel data does not match the size")
    stride = width * 3
    raw = bytearray()
    for y in range(height):
        row = rgb[y * stride:(y + 1) * stride]
        raw.append(1)
        raw += bytes((row[i] - (row[i - 3] if i >= 3 else 0)) & 0xFF for i in range(stride))
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + _chunk(b"IEND", b""))


def encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    """An 8-bit RGBA, non-interlaced PNG from ``rgba`` (``width * height * 4`` bytes, top row first); Sub
    filter like :func:`encode_png`."""
    if width < 1 or height < 1 or len(rgba) != width * height * 4:
        raise ValueError("pixel data does not match the size")
    stride = width * 4
    raw = bytearray()
    for y in range(height):
        row = rgba[y * stride:(y + 1) * stride]
        raw.append(1)
        raw += bytes((row[i] - (row[i - 4] if i >= 4 else 0)) & 0xFF for i in range(stride))
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + _chunk(b"IEND", b""))


# -- seeded, wrapping noise --------------------------------------------------------------------


def _hash01(ix: int, iy: int, seed: int) -> float:
    n = (ix * 374761393 + iy * 668265263 + seed * 2246822519) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    n ^= n >> 16
    return n / 4294967295.0


class _Lattice:
    """Value noise on a ``px`` by ``py`` lattice that wraps, so a texture using whole periods tiles."""

    def __init__(self, px: int, py: int, seed: int) -> None:
        self.px, self.py = px, py
        self.v = [[_hash01(x, y, seed) for x in range(px)] for y in range(py)]

    def at(self, u: float, v: float) -> float:
        """The noise at lattice position (u, v), each wrapped into its period."""
        x0, y0 = math.floor(u), math.floor(v)
        fx, fy = u - x0, v - y0
        fx, fy = fx * fx * (3 - 2 * fx), fy * fy * (3 - 2 * fy)
        x0, y0 = x0 % self.px, y0 % self.py
        x1, y1 = (x0 + 1) % self.px, (y0 + 1) % self.py
        r0, r1 = self.v[y0], self.v[y1]
        a = r0[x0] + (r0[x1] - r0[x0]) * fx
        b = r1[x0] + (r1[x1] - r1[x0]) * fx
        return a + (b - a) * fy


class _Fbm:
    """Fractal noise: ``octaves`` lattices of period ``fx * 2**i`` by ``fy * 2**i``; the result is 0..1."""

    def __init__(self, fx: int, fy: int, octaves: int, seed: int) -> None:
        self.layers = [(_Lattice(fx << i, fy << i, seed * 31 + i), 0.5 ** i) for i in range(octaves)]
        self.norm = sum(w for _, w in self.layers)

    def at(self, fu: float, fv: float) -> float:
        """At fraction (fu, fv) of the texture, each 0..1; 1.0 wraps back to 0.0."""
        total = 0.0
        for lat, w in self.layers:
            total += w * lat.at(fu * lat.px, fv * lat.py)
        return total / self.norm


def _mix(a: Color, b: Color, t: float) -> Color:
    t = min(max(t, 0.0), 1.0)
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


def _pixels(size: int, fn: Callable[[int, int], Color], width: Optional[int] = None) -> bytes:
    out = bytearray()
    for y in range(size):
        for x in range(width or size):
            r, g, b = fn(x, y)
            out += bytes((min(max(int(r + 0.5), 0), 255), min(max(int(g + 0.5), 0), 255),
                          min(max(int(b + 0.5), 0), 255)))
    return bytes(out)


def _speckle(x: int, y: int, seed: int, amount: float) -> float:
    return (_hash01(x, y, seed) - 0.5) * 2 * amount


# -- textures ----------------------------------------------------------------------------------


def _grass(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    big, blades = _Fbm(4, 4, 5, seed), _Fbm(S // 4, S // 16, 2, seed + 1)
    dark, light = (46.0, 84.0, 30.0), (108.0, 152.0, 56.0)

    def px(x: int, y: int) -> Color:
        c = _mix(dark, light, 0.25 + 0.75 * big.at(x / S, y / S) + 0.35 * (blades.at(x / S, y / S) - 0.5))
        s = _speckle(x, y, seed + 2, 9)
        return (c[0] + s, c[1] + s, c[2] + s * 0.6)
    return _pixels(S, px)


def _sand(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    big = _Fbm(3, 3, 5, seed)
    lo, hi = (196.0, 174.0, 120.0), (230.0, 212.0, 160.0)

    def px(x: int, y: int) -> Color:
        c = _mix(lo, hi, big.at(x / S, y / S) * 1.2 - 0.1)
        s = _speckle(x, y, seed + 1, 8)
        return (c[0] + s, c[1] + s, c[2] + s)
    return _pixels(S, px)


def _rock(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    big, fine = _Fbm(3, 3, 4, seed), _Fbm(8, 8, 3, seed + 1)
    lo, hi = (92.0, 88.0, 82.0), (150.0, 142.0, 130.0)

    def px(x: int, y: int) -> Color:
        c = _mix(lo, hi, big.at(x / S, y / S))
        crack = abs(fine.at(x / S, y / S) - 0.5) * 2          # near 0 along a ridge line
        shade = 1.0 - 0.3 * max(0.0, 1.0 - crack * 6.0)
        s = _speckle(x, y, seed + 2, 7)
        return (c[0] * shade + s, c[1] * shade + s, c[2] * shade + s)
    return _pixels(S, px)


def _dirt(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    big, fine = _Fbm(4, 4, 5, seed), _Fbm(16, 16, 3, seed + 1)
    lo, hi = (104.0, 76.0, 50.0), (156.0, 120.0, 82.0)

    def px(x: int, y: int) -> Color:
        c = _mix(lo, hi, 0.2 + 0.8 * big.at(x / S, y / S))
        pebble = 1.0 if fine.at(x / S, y / S) > 0.66 else 0.0
        s = _speckle(x, y, seed + 2, 10) - 14 * pebble
        return (c[0] + s, c[1] + s, c[2] + s)
    return _pixels(S, px)


def _wood(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    grain = _Fbm(2, 64, 3, seed)
    knots = _Fbm(4, 4, 2, seed + 1)
    plank = S // 4
    lo, hi = (112.0, 76.0, 42.0), (170.0, 122.0, 70.0)

    def px(x: int, y: int) -> Color:
        which = x // plank
        tone = 0.12 * _hash01(which, 0, seed + 3)
        c = _mix(lo, hi, 0.25 + 0.6 * grain.at(x / S, y / S) + tone + 0.2 * (knots.at(x / S, y / S) - 0.5))
        edge = x % plank
        shade = 0.5 if edge in (0, plank - 1) else 1.0
        return (c[0] * shade, c[1] * shade, c[2] * shade)
    return _pixels(S, px)


def _stone(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    mottle = _Fbm(8, 8, 3, seed)
    bw, bh = S // 4, S // 8
    lo, hi = (112.0, 110.0, 106.0), (168.0, 164.0, 156.0)

    def px(x: int, y: int) -> Color:
        row = y // bh
        xs = (x + (bw // 2 if row % 2 else 0)) % S
        col = xs // bw
        tone = _hash01(col, row, seed + 1)
        c = _mix(lo, hi, 0.2 + 0.5 * tone + 0.3 * mottle.at(x / S, y / S))
        mortar = xs % bw in (0, 1) or y % bh in (0, 1)
        k = 0.55 if mortar else 1.0
        s = _speckle(x, y, seed + 2, 6)
        return (c[0] * k + s, c[1] * k + s, c[2] * k + s)
    return _pixels(S, px)


def _roof(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    mottle = _Fbm(8, 8, 2, seed)
    tw = th = S // 8

    def px(x: int, y: int) -> Color:
        row = y // th
        xs = (x + (tw // 2 if row % 2 else 0)) % S
        col = xs // tw
        base = _mix((150.0, 56.0, 40.0), (196.0, 96.0, 58.0), _hash01(col, row, seed + 1) * 0.8
                    + 0.3 * mottle.at(x / S, y / S))
        lip = (y % th) / th                                  # darker toward the lower edge of a tile
        k = 1.0 - 0.45 * lip ** 3
        if xs % tw == 0 or y % th == th - 1:
            k *= 0.55
        s = _speckle(x, y, seed + 2, 5)
        return (base[0] * k + s, base[1] * k + s, base[2] * k + s)
    return _pixels(S, px)


def _leaves(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    blot, fine = _Fbm(8, 8, 3, seed), _Fbm(32, 32, 2, seed + 1)
    lo, hi = (22.0, 70.0, 28.0), (76.0, 140.0, 48.0)

    def px(x: int, y: int) -> Color:
        c = _mix(lo, hi, 0.15 + 0.55 * blot.at(x / S, y / S) + 0.5 * (fine.at(x / S, y / S) - 0.5))
        s = _speckle(x, y, seed + 2, 8)
        return (c[0] + s, c[1] + s, c[2] + s * 0.5)
    return _pixels(S, px)


def _plaster(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    big = _Fbm(4, 4, 4, seed)

    def px(x: int, y: int) -> Color:
        c = _mix((214.0, 202.0, 172.0), (238.0, 230.0, 208.0), big.at(x / S, y / S))
        s = _speckle(x, y, seed + 1, 4)
        return (c[0] + s, c[1] + s, c[2] + s)
    return _pixels(S, px)


def _water(seed: int, S: int = TEXTURE_SIZE) -> bytes:
    """Teal water with soft ripple bands and a few pale glints; tiles like the other textures."""
    big, ripple = _Fbm(3, 3, 4, seed), _Fbm(S // 16, S // 32, 2, seed + 1)
    deep, shallow = (22.0, 78.0, 110.0), (70.0, 150.0, 170.0)

    def px(x: int, y: int) -> Color:
        band = 0.5 + 0.5 * math.sin(2 * math.pi * (3 * y / S + 1.5 * ripple.at(x / S, y / S)))
        c = _mix(deep, shallow, 0.25 + 0.5 * big.at(x / S, y / S) + 0.25 * band)
        glint = 40.0 if ripple.at(x / S, y / S) > 0.78 else 0.0
        s = _speckle(x, y, seed + 2, 4)
        return (c[0] + glint + s, c[1] + glint + s, c[2] + glint * 0.8 + s)
    return _pixels(S, px)


#: The ground-cover card (``derive_cover.TEXTURE``): a transparent square with a clump of grass blades that
#: rise from the bottom edge and fan out upward (the client stands it upright, bottom at the ground).
TUFT_SIZE = 128
TUFT_BLADES = 15


def _tuft(seed: int, S: int = TUFT_SIZE) -> bytes:
    """RGBA pixels: ``TUFT_BLADES`` thin tapering blades, rooted along the bottom edge, leaning outward
    and bending a little, in a few greens near the terrain grass, dark at the root and lighter at the tip."""
    blades = []
    for k in range(TUFT_BLADES):
        u = (k + 0.5) / TUFT_BLADES * 2 - 1                              # -1 .. 1 across the clump
        root = S * (0.5 + 0.30 * u + 0.05 * (_hash01(k, 0, seed) - 0.5))
        height = S * (0.95 - 0.40 * abs(u) ** 1.5) * (0.85 + 0.15 * _hash01(k, 1, seed))
        lean = u * 0.45 + (_hash01(k, 2, seed) - 0.5) * 0.25               # sideways drift per unit height
        bend = (_hash01(k, 3, seed) - 0.5) * 0.35 + u * 0.15
        width = S * (0.032 + 0.016 * _hash01(k, 4, seed))
        tone = (_hash01(k, 5, seed) - 0.5) * 2
        blades.append((_hash01(k, 6, seed), root, height, lean, bend, width, tone))
    blades.sort()                                                        # a stable back-to-front order
    cover = [0.0] * (S * S)
    shade = [0.0] * (S * S)
    tint = [0.0] * (S * S)
    for _, root, height, lean, bend, width, tone in blades:
        for y in range(S):
            t = (S - 1 - y + 0.5) / height
            if not 0.0 <= t <= 1.0:
                continue
            cx = root + height * (lean * t + bend * t * t)
            half = width * (1.0 - t ** 1.3) + 0.35                        # tapers to a point
            for x in range(max(int(cx - half - 1), 0), min(int(cx + half + 2), S)):
                edge = min(max(half - abs(x + 0.5 - cx) + 0.5, 0.0), 1.0)    # one pixel of soft edge
                i = y * S + x
                if edge > 0.0 and edge >= cover[i] * 0.999:
                    cover[i], shade[i], tint[i] = max(edge, cover[i]), t, tone
    out = bytearray()
    for y in range(S):
        for x in range(S):
            i = y * S + x
            r, g, b = _mix((42.0, 84.0, 27.0), (132.0, 180.0, 62.0), shade[i] ** 1.2)
            n = _speckle(x, y, seed + 3, 5) + tint[i] * 9
            out += bytes((min(max(int(r + n * 0.7 + 0.5), 0), 255), min(max(int(g + n + 0.5), 0), 255),
                          min(max(int(b + n * 0.4 + 0.5), 0), 255), int(cover[i] * 255 + 0.5)))
    return bytes(out)


ZENITH = (62.0, 112.0, 206.0)
HORIZON = (158.0, 198.0, 236.0)
#: Fog colour that matches the horizon band of the sky (0..1), for the world file's sky entry.
SKY_FOG = tuple(round(c / 255.0, 3) for c in HORIZON)


def _sky_sides(seed: int) -> List[bytes]:
    """Front, right, back, left: 256 square images cut from one wrapped 1024 wide cloud strip.

    Rows 0..127 are the visible half (zenith at row 0, horizon at row 127); the lower half repeats
    the horizon colour, which is never drawn.
    """
    S, W = SKY_SIZE, SKY_SIZE * 4
    half = S // 2
    clouds = _Fbm(8, 2, 5, seed)
    wisps = _Fbm(16, 4, 2, seed + 1)

    def px(x: int, y: int) -> Color:
        t = min(y, half) / half                              # 0 zenith .. 1 horizon
        base = _mix(ZENITH, HORIZON, t ** 1.4)
        density = clouds.at(x / W, t * 0.5)
        density = max(0.0, density + 0.18 * (wisps.at(x / W, t * 0.5) - 0.5) - 0.50) * 4.0
        window = math.sin(math.pi * min(max(t, 0.0), 1.0)) ** 0.8   # none at the zenith and the horizon rim
        cloud = min(1.0, density) * window * 0.9
        return _mix(base, (252.0, 252.0, 255.0), cloud)

    strip = _pixels(S, px, W)
    out = []
    for k in range(4):
        rows = b"".join(strip[(y * W + k * S) * 3:(y * W + (k + 1) * S) * 3] for y in range(S))
        out.append(encode_png(S, S, rows))
    return out


def _sky_top(seed: int) -> bytes:
    S = SKY_SIZE
    clouds = _Fbm(4, 4, 5, seed + 5)

    def px(x: int, y: int) -> Color:
        edge = min(x, y, S - 1 - x, S - 1 - y) / (S / 2)       # 0 at the border, 1 in the middle
        d = max(0.0, clouds.at(x / S, y / S) - 0.52) * 4.0
        cloud = min(1.0, d) * min(1.0, edge * 3.0) * 0.8
        return _mix(ZENITH, (252.0, 252.0, 255.0), cloud)
    return _pixels(S, px)


def _sky_bottom() -> bytes:
    S = SKY_SIZE
    return encode_png(S, S, bytes(int(c) for c in HORIZON) * (S * S))


# -- .3ds writer ---------------------------------------------------------------------------------


def _c(cid: int, payload: bytes = b"") -> bytes:
    return struct.pack("<HI", cid, 6 + len(payload)) + payload


def _name(text: str) -> bytes:
    return text.encode("latin-1") + b"\x00"


class Mesh:
    """Triangles that share one material, with per-vertex texture coordinates."""

    def __init__(self, name: str, material: str) -> None:
        self.name, self.material = name, material
        self.verts: List[Tuple[float, float, float]] = []
        self.uvs: List[Tuple[float, float]] = []
        self.faces: List[Tuple[int, int, int]] = []

    def quad(self, pts: Sequence[Tuple[float, float, float]], uvs: Sequence[Tuple[float, float]]) -> None:
        """A quad with its own four vertices (a hard edge), corners counter-clockwise from outside."""
        base = len(self.verts)
        self.verts += [tuple(float(v) for v in p) for p in pts]            # type: ignore[misc]
        self.uvs += [tuple(float(v) for v in t) for t in uvs]              # type: ignore[misc]
        self.faces += [(base, base + 1, base + 2), (base, base + 2, base + 3)]

    def tri(self, pts, uvs) -> None:
        base = len(self.verts)
        self.verts += [tuple(float(v) for v in p) for p in pts]
        self.uvs += [tuple(float(v) for v in t) for t in uvs]
        self.faces.append((base, base + 1, base + 2))

    def box(self, x0: float, x1: float, y0: float, y1: float, z0: float, z1: float, tile: float = 1.0) -> None:
        """An axis-aligned box; texture coordinates follow the world axes, ``tile`` metres per repeat."""
        def xs(c): return x0 if c < 0 else x1
        def ys(c): return y0 if c < 0 else y1
        def zs(c): return z0 if c < 0 else z1
        faces = (
            ((1, -1, -1), (1, 1, -1), (1, 1, 1), (1, -1, 1)),
            ((-1, 1, -1), (-1, -1, -1), (-1, -1, 1), (-1, 1, 1)),
            ((1, 1, -1), (-1, 1, -1), (-1, 1, 1), (1, 1, 1)),
            ((-1, -1, -1), (1, -1, -1), (1, -1, 1), (-1, -1, 1)),
            ((-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1)),
            ((-1, 1, -1), (1, 1, -1), (1, -1, -1), (-1, -1, -1)),
        )
        for corners in faces:
            pts = [(xs(a), ys(b), zs(c)) for a, b, c in corners]
            if corners[0][0] == corners[1][0] == 1 or corners[0][0] == corners[1][0] == -1:
                uv = [(p[1] / tile, p[2] / tile) for p in pts]
            elif corners[0][1] == corners[1][1]:
                uv = [(p[0] / tile, p[2] / tile) for p in pts]
            else:
                uv = [(p[0] / tile, p[1] / tile) for p in pts]
            self.quad(pts, uv)

    def prism(self, cx: float, cy: float, z0: float, z1: float, r0: float, r1: float, sides: int,
              tile: float = 1.0, cap_top: bool = True, cap_bottom: bool = False) -> None:
        """A ``sides`` sided column or cone from radius ``r0`` at z0 to ``r1`` at z1 (smooth sides)."""
        base = len(self.verts)
        for ring, (z, r) in enumerate(((z0, r0), (z1, r1))):
            for i in range(sides + 1):
                a = 2 * math.pi * i / sides
                self.verts.append((cx + r * math.cos(a), cy + r * math.sin(a), z))
                self.uvs.append((2 * math.pi * max(r0, r1) * i / sides / tile, z / tile))
        n = sides + 1
        for i in range(sides):
            a, b, c, d = base + i, base + i + 1, base + n + i + 1, base + n + i
            if r1 <= 1e-6:
                self.faces.append((a, b, d))
            else:
                self.faces += [(a, b, c), (a, c, d)]
        for z, r, top in ((z0, r0, False), (z1, r1, True)):
            if r <= 1e-6 or (top and not cap_top) or (not top and not cap_bottom):
                continue
            centre = len(self.verts)
            self.verts.append((cx, cy, z))
            self.uvs.append((0.0, 0.0))
            ring0 = len(self.verts)
            for i in range(sides):
                a = 2 * math.pi * i / sides
                self.verts.append((cx + r * math.cos(a), cy + r * math.sin(a), z))
                self.uvs.append(((r * math.cos(a)) / tile, (r * math.sin(a)) / tile))
            for i in range(sides):
                p, q = ring0 + i, ring0 + (i + 1) % sides
                self.faces.append((centre, p, q) if top else (centre, q, p))


class Model3ds:
    """A shape: materials (name -> texture file name, colour) and meshes; ``to_bytes`` is the file."""

    def __init__(self) -> None:
        self.materials: Dict[str, Tuple[str, Color]] = {}
        self.transparency: Dict[str, int] = {}
        self.meshes: List[Mesh] = []

    def material(self, name: str, texture: str = "", color: Color = (0.8, 0.8, 0.8),
                 transparency: int = 0) -> None:
        """``transparency`` is the .3ds percentage (0 opaque, 100 invisible); 0 writes no chunk."""
        self.materials[name] = (texture, color)
        if transparency:
            self.transparency[name] = max(0, min(100, int(transparency)))

    def mesh(self, name: str, material: str) -> Mesh:
        if material not in self.materials:
            raise KeyError(material)
        m = Mesh(name, material)
        self.meshes.append(m)
        return m

    def to_bytes(self) -> bytes:
        editor = _c(0x3D3E, struct.pack("<I", 3))
        for name, (texture, color) in self.materials.items():
            body = _c(0xA000, _name(name))
            body += _c(0xA020, _c(0x0011, bytes(int(round(v * 255)) for v in color)))
            if name in self.transparency:
                body += _c(0xA050, _c(0x0030, struct.pack("<H", self.transparency[name])))
            if texture:
                body += _c(0xA200, _c(0x0030, struct.pack("<H", 100)) + _c(0xA300, _name(texture)))
            editor += _c(0xAFFF, body)
        for mesh in self.meshes:
            if not mesh.faces:
                continue
            if len(mesh.verts) > 65535 or len(mesh.faces) > 65535:
                raise ValueError("mesh %s is too big for a .3ds file" % mesh.name)
            tri = _c(0x4110, struct.pack("<H", len(mesh.verts)) + b"".join(struct.pack("<3f", *v) for v in mesh.verts))
            tri += _c(0x4140, struct.pack("<H", len(mesh.uvs)) + b"".join(struct.pack("<2f", *t) for t in mesh.uvs))
            faces = struct.pack("<H", len(mesh.faces)) + b"".join(struct.pack("<4H", a, b, c, 0)
                                                                    for a, b, c in mesh.faces)
            faces += _c(0x4130, _name(mesh.material) + struct.pack("<H", len(mesh.faces))
                        + b"".join(struct.pack("<H", i) for i in range(len(mesh.faces))))
            tri += _c(0x4120, faces)
            editor += _c(0x4000, _name(mesh.name) + _c(0x4100, tri))
        return _c(0x4D4D, _c(0x0002, struct.pack("<I", 3)) + _c(0x3D3D, editor))


# -- shapes ---------------------------------------------------------------------------------------


def _tower() -> Model3ds:
    m = Model3ds()
    m.material("stone", "stone.png")
    m.material("roof", "roof.png")
    m.material("wood", "wood.png")
    s = m.mesh("body", "stone")
    s.box(-3.0, 3.0, -3.0, 3.0, 0.0, 0.6, 2.0)                      # plinth
    s.prism(0, 0, 0.6, 9.0, 2.3, 2.0, 8, 2.0, cap_top=False)        # tapering eight sided shaft
    s.prism(0, 0, 9.0, 9.6, 2.7, 2.7, 8, 2.0, cap_top=False)        # overhanging gallery
    s.prism(0, 0, 9.0, 9.0, 2.7, 2.0, 8, 2.0, cap_top=False)
    r = m.mesh("roof", "roof")
    r.prism(0, 0, 9.6, 13.0, 2.9, 0.0, 8, 2.0, cap_top=False)
    w = m.mesh("door", "wood")
    w.box(-0.7, 0.7, -2.35, -2.0, 0.6, 2.6, 1.0)
    return m


def _crate() -> Model3ds:
    m = Model3ds()
    m.material("wood", "wood.png")
    b = m.mesh("crate", "wood")
    b.box(-0.5, 0.5, -0.5, 0.5, 0.0, 1.0, 1.0)
    b.box(-0.53, 0.53, -0.53, -0.47, 0.0, 1.0, 1.0)                  # a slat on the front edge for relief
    return m


def _signpost() -> Model3ds:
    m = Model3ds()
    m.material("wood", "wood.png")
    b = m.mesh("post", "wood")
    b.box(-0.07, 0.07, -0.07, 0.07, 0.0, 2.3, 1.0)
    b.box(-0.55, 0.55, -0.12, -0.07, 1.4, 2.0, 1.0)                  # board on the -y side
    b.box(-0.55, 0.55, 0.07, 0.12, 1.4, 2.0, 1.0)
    return m


def _tree() -> Model3ds:
    m = Model3ds()
    m.material("wood", "wood.png")
    m.material("leaves", "leaves.png")
    t = m.mesh("trunk", "wood")
    t.prism(0, 0, 0.0, 2.4, 0.28, 0.2, 8, 1.0, cap_top=False)
    f = m.mesh("foliage", "leaves")
    f.prism(0, 0, 1.6, 3.6, 1.9, 0.9, 10, 2.0, cap_top=False, cap_bottom=True)
    f.prism(0, 0, 3.0, 5.2, 1.5, 0.6, 10, 2.0, cap_top=False, cap_bottom=True)
    f.prism(0, 0, 4.4, 6.6, 1.0, 0.0, 10, 2.0)
    return m


def _lantern() -> Model3ds:
    m = Model3ds()
    m.material("wood", "wood.png")
    m.material("stone", "stone.png")
    m.material("flame", "", (1.0, 0.86, 0.45))
    p = m.mesh("post", "wood")
    p.box(-0.06, 0.06, -0.06, 0.06, 0.0, 2.3, 1.0)
    p.box(-0.3, 0.3, -0.3, 0.3, 2.62, 2.7, 1.0)                      # cap
    p.box(-0.22, 0.22, -0.22, 0.22, 2.3, 2.34, 1.0)                  # tray
    f = m.mesh("flame", "flame")
    f.box(-0.18, 0.18, -0.18, 0.18, 2.34, 2.62, 1.0)
    b = m.mesh("base", "stone")
    b.box(-0.2, 0.2, -0.2, 0.2, 0.0, 0.25, 1.0)
    return m


def _wall() -> Model3ds:
    m = Model3ds()
    m.material("stone", "stone.png")
    b = m.mesh("wall", "stone")
    b.box(-2.0, 2.0, -0.25, 0.25, 0.0, 0.9, 1.5)
    b.box(-2.0, 2.0, -0.32, 0.32, 0.9, 1.0, 1.5)                     # capstone course
    return m


def _house() -> Model3ds:
    m = Model3ds()
    m.material("plaster", "plaster.png")
    m.material("roof", "roof.png")
    m.material("wood", "wood.png")
    m.material("stone", "stone.png")
    m.material("glass", "", (0.28, 0.38, 0.5))
    hx, hy, wall, peak, over = 3.0, 2.5, 3.0, 5.0, 0.45
    w = m.mesh("walls", "plaster")
    w.box(-hx, hx, -hy, hy, 0.0, wall, 2.0)
    g = m.mesh("gables", "plaster")                                  # gable triangles above the walls
    g.tri([(hx, -hy, wall), (hx, hy, wall), (hx, 0, peak)], [(0, 0), (2.5, 0), (1.25, 1.0)])
    g.tri([(-hx, hy, wall), (-hx, -hy, wall), (-hx, 0, peak)], [(0, 0), (2.5, 0), (1.25, 1.0)])
    r = m.mesh("roof", "roof")
    ox, oy = hx + over, hy + over
    r.quad([(-ox, -oy, wall - 0.35), (ox, -oy, wall - 0.35), (ox, 0, peak + 0.1), (-ox, 0, peak + 0.1)],
           [(0, 0), (ox * 2 / 2.0, 0), (ox * 2 / 2.0, 1.8), (0, 1.8)])
    r.quad([(ox, oy, wall - 0.35), (-ox, oy, wall - 0.35), (-ox, 0, peak + 0.1), (ox, 0, peak + 0.1)],
           [(0, 0), (ox * 2 / 2.0, 0), (ox * 2 / 2.0, 1.8), (0, 1.8)])
    r.quad([(ox, -oy, wall - 0.35), (ox, oy, wall - 0.35), (ox - 0.05, oy - 0.05, wall - 0.4),
            (ox - 0.05, -oy + 0.05, wall - 0.4)], [(0, 0), (1, 0), (1, 0.1), (0, 0.1)])
    r.quad([(-ox, oy, wall - 0.35), (-ox, -oy, wall - 0.35), (-ox + 0.05, -oy + 0.05, wall - 0.4),
            (-ox + 0.05, oy - 0.05, wall - 0.4)], [(0, 0), (1, 0), (1, 0.1), (0, 0.1)])
    d = m.mesh("door", "wood")
    d.box(-0.6, 0.6, -hy - 0.06, -hy + 0.02, 0.0, 2.2, 1.0)           # the door is in the -y wall
    gl = m.mesh("windows", "glass")
    for x in (-1.9, 1.9):
        gl.box(x - 0.45, x + 0.45, -hy - 0.04, -hy + 0.02, 1.2, 2.2, 1.0)
    gl.box(hx - 0.02, hx + 0.04, -0.5, 0.5, 1.2, 2.2, 1.0)
    st = m.mesh("chimney", "stone")
    st.box(1.6, 2.4, 0.4, 1.0, wall, peak + 0.9, 1.0)
    return m


# -- scene objects for a world derived from 2D tiles (world3d/derive_objects.py) ----------------------
#
# Every shape stands on z = 0 with its centre at x = y = 0 and faces -y with its front (the 2D south,
# where a house has its door); the house variants share the nominal footprint of ``_house`` (6 x 5 m
# walls) so the derive scales one set of numbers to any footprint.


def _bush() -> Model3ds:
    m = Model3ds()
    m.material("leaves", "leaves.png")
    f = m.mesh("bush", "leaves")
    f.prism(0, 0, 0.0, 0.45, 0.62, 0.66, 9, 1.0, cap_top=False)
    f.prism(0, 0, 0.45, 0.95, 0.66, 0.3, 9, 1.0, cap_top=True)
    f.prism(0.34, 0.12, 0.0, 0.4, 0.34, 0.36, 7, 1.0, cap_top=False)
    f.prism(0.34, 0.12, 0.4, 0.72, 0.36, 0.1, 7, 1.0, cap_top=True)
    return m


def _boulder() -> Model3ds:
    m = Model3ds()
    m.material("rock", "rock.png")
    r = m.mesh("boulder", "rock")
    r.prism(0, 0, 0.0, 0.42, 0.7, 0.82, 7, 1.5, cap_top=False)
    r.prism(0, 0, 0.42, 0.86, 0.82, 0.45, 7, 1.5, cap_top=True)
    r.prism(0.52, -0.3, 0.0, 0.36, 0.34, 0.3, 5, 1.5, cap_top=True)
    return m


def _sign() -> Model3ds:
    m = Model3ds()
    m.material("wood", "wood.png")
    b = m.mesh("sign", "wood")
    b.box(-0.06, 0.06, -0.06, 0.06, 0.0, 1.35, 1.0)
    b.box(-0.5, 0.5, -0.13, -0.06, 0.8, 1.35, 1.0)                    # the board faces -y
    b.box(-0.55, 0.55, -0.14, -0.1, 1.3, 1.38, 1.0)                   # cap rail
    return m


def _chest() -> Model3ds:
    m = Model3ds()
    m.material("wood", "wood.png")
    m.material("brass", "", (0.82, 0.64, 0.2))
    w = m.mesh("body", "wood")
    w.box(-0.55, 0.55, -0.36, 0.36, 0.0, 0.5, 1.0)
    w.box(-0.55, 0.55, -0.36, 0.36, 0.5, 0.58, 1.0)
    lid = m.mesh("lid", "wood")
    lid.box(-0.5, 0.5, -0.32, 0.32, 0.58, 0.78, 1.0)
    br = m.mesh("brass", "brass")
    for x in (-0.38, 0.38):
        br.box(x - 0.045, x + 0.045, -0.39, 0.39, 0.0, 0.8, 1.0)       # bands
    br.box(-0.07, 0.07, -0.41, -0.34, 0.46, 0.7, 1.0)                  # lock plate on the -y face
    return m


def _marker() -> Model3ds:
    """A flat one metre pad: a door or link marker, scaled to the link rectangle."""
    m = Model3ds()
    m.material("pad", "", (1.0, 0.82, 0.18), transparency=45)
    m.material("rim", "", (1.0, 0.95, 0.6), transparency=25)
    p = m.mesh("pad", "pad")
    p.box(-0.5, 0.5, -0.5, 0.5, 0.0, 0.05, 1.0)
    r = m.mesh("rim", "rim")
    r.box(-0.5, 0.5, -0.5, -0.44, 0.05, 0.1, 1.0)
    r.box(-0.5, 0.5, 0.44, 0.5, 0.05, 0.1, 1.0)
    r.box(-0.5, -0.44, -0.44, 0.44, 0.05, 0.1, 1.0)
    r.box(0.44, 0.5, -0.44, 0.44, 0.05, 0.1, 1.0)
    return m


def _blocker() -> Model3ds:
    """Something small that blocks and the tiles do not name: a cluster of stone fence posts on a low
    footing (the derive stretches it over the tiles it stands for, so the posts spread to its corners)."""
    m = Model3ds()
    m.material("stone", "stone.png")
    s = m.mesh("posts", "stone")
    s.box(-0.5, 0.5, -0.5, 0.5, 0.0, 0.12, 1.0)                       # the footing
    for px in (-0.36, 0.36):
        for py in (-0.36, 0.36):
            s.box(px - 0.1, px + 0.1, py - 0.1, py + 0.1, 0.12, 0.9, 1.0)
            s.box(px - 0.13, px + 0.13, py - 0.13, py + 0.13, 0.9, 0.98, 1.0)   # cap
    return m


def _curb() -> Model3ds:
    """A low solid stone wall segment: the shape of a run of blocking tiles the tiles do not name (a footing, a
    step, the trim along a house). It fills its unit square, so the derive stretches it over a whole rectangle of
    tiles and a run reads as one wall instead of a cluster of posts per tile."""
    m = Model3ds()
    m.material("stone", "stone.png")
    s = m.mesh("curb", "stone")
    s.box(-0.5, 0.5, -0.5, 0.5, 0.0, 0.78, 1.0)
    s.box(-0.5, 0.5, -0.5, 0.5, 0.78, 0.86, 1.0)                      # capstone course
    return m


def _hip_roof(r: Mesh, ox: float, oy: float, eave: float, peak: float, ridge: float) -> None:
    """A hip roof over a 2 ox by 2 oy rectangle; the ridge runs along x from -ridge to +ridge."""
    r.quad([(-ox, -oy, eave), (ox, -oy, eave), (ridge, 0, peak), (-ridge, 0, peak)],
           [(0, 0), (ox, 0), (ox, 1.6), (0, 1.6)])
    r.quad([(ox, oy, eave), (-ox, oy, eave), (-ridge, 0, peak), (ridge, 0, peak)],
           [(0, 0), (ox, 0), (ox, 1.6), (0, 1.6)])
    r.tri([(ox, -oy, eave), (ox, oy, eave), (ridge, 0, peak)], [(0, 0), (oy, 0), (oy / 2, 1.6)])
    r.tri([(-ox, oy, eave), (-ox, -oy, eave), (-ridge, 0, peak)], [(0, 0), (oy, 0), (oy / 2, 1.6)])


def _house_door_and_windows(m: Model3ds, hy: float, wall: float, xs: Sequence[float]) -> None:
    d = m.mesh("door", "wood")
    d.box(-0.6, 0.6, -hy - 0.06, -hy + 0.02, 0.0, 2.2, 1.0)
    gl = m.mesh("windows", "glass")
    for x in xs:
        gl.box(x - 0.45, x + 0.45, -hy - 0.04, -hy + 0.02, 1.2, min(2.2, wall - 0.5), 1.0)


def _house_cottage() -> Model3ds:
    """A stone cottage under a hip roof, with a chimney on the roof."""
    m = Model3ds()
    for name, tex in (("stone", "stone.png"), ("roof", "roof.png"), ("wood", "wood.png")):
        m.material(name, tex)
    m.material("glass", "", (0.28, 0.38, 0.5))
    hx, hy, wall, peak, over = 3.0, 2.5, 2.8, 4.6, 0.4
    m.mesh("walls", "stone").box(-hx, hx, -hy, hy, 0.0, wall, 1.5)
    _hip_roof(m.mesh("roof", "roof"), hx + over, hy + over, wall - 0.3, peak, hx - hy + 0.4)
    _house_door_and_windows(m, hy, wall, (-1.9, 1.9))
    m.mesh("chimney", "stone").box(-1.9, -1.2, 0.5, 1.2, wall + 0.6, peak + 0.5, 1.0)
    return m


def _house_timber() -> Model3ds:
    """A timber house whose gable faces the front, with a porch step."""
    m = Model3ds()
    for name, tex in (("wood", "wood.png"), ("roof", "roof.png"), ("stone", "stone.png"),
                      ("plaster", "plaster.png")):
        m.material(name, tex)
    m.material("glass", "", (0.28, 0.38, 0.5))
    hx, hy, wall, peak, over = 3.0, 2.5, 3.2, 5.6, 0.4
    m.mesh("walls", "wood").box(-hx, hx, -hy, hy, 0.0, wall, 2.0)
    g = m.mesh("gables", "plaster")
    g.tri([(-hx, -hy - 0.02, wall), (hx, -hy - 0.02, wall), (0, -hy - 0.02, peak)], [(0, 0), (3, 0), (1.5, 1.2)])
    g.tri([(hx, hy + 0.02, wall), (-hx, hy + 0.02, wall), (0, hy + 0.02, peak)], [(0, 0), (3, 0), (1.5, 1.2)])
    r = m.mesh("roof", "roof")
    ox, oy = hx + over, hy + over
    r.quad([(ox, -oy, wall - 0.3), (ox, oy, wall - 0.3), (0.05, oy, peak + 0.05), (0.05, -oy, peak + 0.05)],
           [(0, 0), (oy, 0), (oy, 1.8), (0, 1.8)])
    r.quad([(-ox, oy, wall - 0.3), (-ox, -oy, wall - 0.3), (-0.05, -oy, peak + 0.05), (-0.05, oy, peak + 0.05)],
           [(0, 0), (oy, 0), (oy, 1.8), (0, 1.8)])
    _house_door_and_windows(m, hy, wall, (-1.9, 1.9))
    m.mesh("step", "stone").box(-1.0, 1.0, -hy - 0.6, -hy, 0.0, 0.25, 1.0)
    return m


def _house_block() -> Model3ds:
    """A flat roofed building with a parapet and a front awning (a shop or a hall)."""
    m = Model3ds()
    for name, tex in (("plaster", "plaster.png"), ("stone", "stone.png"), ("wood", "wood.png"),
                      ("roof", "roof.png")):
        m.material(name, tex)
    m.material("glass", "", (0.28, 0.38, 0.5))
    hx, hy, wall = 3.0, 2.5, 3.3
    m.mesh("walls", "plaster").box(-hx, hx, -hy, hy, 0.0, wall, 2.0)
    p = m.mesh("parapet", "stone")
    p.box(-hx - 0.1, hx + 0.1, -hy - 0.1, hy + 0.1, wall, wall + 0.45, 1.5)
    r = m.mesh("roof", "roof")
    r.quad([(-hx + 0.2, -hy + 0.2, wall + 0.2), (hx - 0.2, -hy + 0.2, wall + 0.2), (hx - 0.2, hy - 0.2, wall + 0.2),
            (-hx + 0.2, hy - 0.2, wall + 0.2)], [(0, 0), (3, 0), (3, 3), (0, 3)])
    aw = m.mesh("awning", "wood")
    aw.box(-2.4, 2.4, -hy - 0.7, -hy, 2.5, 2.62, 1.0)
    for x in (-2.3, 2.3):
        aw.box(x - 0.05, x + 0.05, -hy - 0.65, -hy - 0.55, 0.0, 2.5, 1.0)
    _house_door_and_windows(m, hy, wall, (-1.9, 1.9))
    return m


def _figure() -> Model3ds:
    m = Model3ds()
    m.material("tunic", "", (0.74, 0.24, 0.2))
    m.material("trousers", "", (0.2, 0.22, 0.34))
    m.material("skin", "", (0.9, 0.72, 0.58))
    m.material("hair", "", (0.22, 0.14, 0.08))
    t = m.mesh("tunic", "tunic")
    t.box(-0.25, 0.25, -0.13, 0.13, 0.85, 1.42, 1.0)
    t.box(-0.37, -0.25, -0.08, 0.08, 1.0, 1.4, 1.0)                  # sleeves
    t.box(0.25, 0.37, -0.08, 0.08, 1.0, 1.4, 1.0)
    p = m.mesh("legs", "trousers")
    p.box(-0.24, -0.02, -0.1, 0.1, 0.0, 0.85, 1.0)
    p.box(0.02, 0.24, -0.1, 0.1, 0.0, 0.85, 1.0)
    s = m.mesh("skin", "skin")
    s.prism(0, 0, 1.42, 1.78, 0.15, 0.13, 10, 1.0, cap_top=True, cap_bottom=True)    # head
    s.box(-0.04, 0.04, 0.12, 0.2, 1.5, 1.6, 1.0)                     # nose: the +y side is the front
    s.box(-0.37, -0.25, -0.08, 0.08, 0.86, 1.0, 1.0)                 # hands
    s.box(0.25, 0.37, -0.08, 0.08, 0.86, 1.0, 1.0)
    h = m.mesh("hair", "hair")
    h.box(-0.14, 0.14, -0.15, 0.0, 1.72, 1.8, 1.0)
    return m


SHAPES: Dict[str, Callable[[], Model3ds]] = {
    "tower.3ds": _tower, "house.3ds": _house, "crate.3ds": _crate, "signpost.3ds": _signpost,
    "tree.3ds": _tree, "lantern.3ds": _lantern, "wall.3ds": _wall, "figure.3ds": _figure,
    "bush.3ds": _bush, "boulder.3ds": _boulder, "sign.3ds": _sign, "chest.3ds": _chest,
    "marker.3ds": _marker, "blocker.3ds": _blocker, "curb.3ds": _curb, "house2.3ds": _house_cottage,
    "house3.3ds": _house_timber, "house4.3ds": _house_block,
}


def build_assets(seed: int = 1) -> Dict[str, bytes]:
    """Every generated file, ``{file name: bytes}``; the same seed gives the same bytes."""
    out: Dict[str, bytes] = {}
    for name, fn in (("grass", _grass), ("sand", _sand), ("rock", _rock), ("dirt", _dirt), ("wood", _wood),
                     ("stone", _stone), ("roof", _roof), ("leaves", _leaves), ("plaster", _plaster), ("water", _water)):
        size = TERRAIN_TEXTURE_SIZE if name in TERRAIN_TEXTURES else TEXTURE_SIZE
        out[name + ".png"] = encode_png(size, size, fn(seed + len(out) * 101, size))
    out["tuft.png"] = encode_png_rgba(TUFT_SIZE, TUFT_SIZE, _tuft(seed + len(out) * 101))
    sides = _sky_sides(seed + 900)
    for name, data in zip(("sky_fr", "sky_rt", "sky_bk", "sky_lf"), sides):
        out[name + ".png"] = data
    out["sky_up.png"] = encode_png(SKY_SIZE, SKY_SIZE, _sky_top(seed + 900))
    out["sky_dn.png"] = _sky_bottom()
    for name, fn in SHAPES.items():
        out[name] = fn().to_bytes()
    return out


def write_assets(directory: Path, seed: int = 1) -> List[Path]:
    """Write :func:`build_assets` into ``directory`` (made if missing); returns the files written.

    Only the fixed names above are written, directly inside ``directory``.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name, data in sorted(build_assets(seed).items()):
        path = directory / name
        path.write_bytes(data)
        written.append(path)
    return written
