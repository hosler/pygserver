"""Tools for building a 3D world: ``python -m pygserver.world3d.tools <command>``.

* ``gen-assets DIR``: write the generated textures and shapes (see :mod:`.assets_gen`).
* ``heightmap-from-image IMAGE --out FILE``: a greyscale or RGB PNG to a ``heightmap`` for
  ``world3d.json`` (a 256 x 256 grid of metres). With ``--merge WORLD.json`` the output is that
  world with its terrain heights replaced.
* ``validate WORLD.json``: load the world as the server would and print what it holds and which
  named files the served folders lack.
* ``convert-world THIRDPARTY.txt --out WORLD.json``: the line based third-party world file to our
  format; what could not be carried over is listed.

Every input is operator supplied but still checked: image and text sizes are capped, a PNG is
read with bounded memory, and the only file a command writes is the one it was given (or the
fixed generated names directly inside the given folder).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import struct
import sys
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .assets_gen import write_assets
from .config3d import (MAX_FILE_BYTES, MAX_OBJECTS, World3DError, load_world3d, parse_world3d)

#: Largest image file read, and the largest decoded image (pixels): a 2048 x 2048 greyscale map.
MAX_IMAGE_FILE_BYTES = 16 << 20
MAX_IMAGE_SIDE = 4096
MAX_IMAGE_PIXELS = 4 << 20
MAX_TEXT_BYTES = 4 << 20
MAX_TEXT_LINES = 200_000
GRID = 256
MAX_LISTED = 50

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ToolError(Exception):
    """A clear, user-facing failure (printed, exit status 1)."""


# -- reading files safely -----------------------------------------------------------------------


def _read_file(path: Path, limit: int, what: str) -> bytes:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ToolError("cannot open %s %s: %s" % (what, path, exc.strerror)) from None
    if not (os.fstat(fd).st_mode & 0o170000) == 0o100000:
        os.close(fd)
        raise ToolError("%s %s is not a regular file" % (what, path))
    with os.fdopen(fd, "rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ToolError("%s %s is larger than %d bytes" % (what, path, limit))
    return data


def _write_file(path: Path, data: bytes) -> None:
    """Write exactly ``path``: not through a symlink, not over a folder."""
    if path.is_symlink() or path.is_dir():
        raise ToolError("will not write to %s (a link or a folder)" % path)
    if not path.parent.is_dir():
        raise ToolError("the folder %s does not exist" % path.parent)
    try:
        path.write_bytes(data)
    except OSError as exc:
        raise ToolError("cannot write %s: %s" % (path, exc.strerror)) from None


# -- PNG reader (8-bit greyscale and RGB, not interlaced) ------------------------------------------


def read_png(data: bytes) -> Tuple[int, int, int, bytes]:
    """``(width, height, channels, pixels)`` of an 8-bit greyscale (1) or RGB (3) non-interlaced PNG.

    Pixels are rows of ``width * channels`` bytes, top row first. The size is checked from the
    header before anything is inflated and the inflate stops at the size the header promises, so a
    header that claims a huge image or a stream that expands far past it costs almost nothing.
    Raises :class:`ToolError` for anything else.
    """
    if data[:8] != PNG_SIGNATURE:
        raise ToolError("not a PNG file")
    at, header, idat, ended = 8, None, [], False
    while at + 12 <= len(data) and not ended:
        length, kind = struct.unpack(">I4s", data[at:at + 8])
        if length > len(data) - at - 12:
            raise ToolError("PNG chunk runs past the end of the file")
        body = data[at + 8:at + 8 + length]
        if zlib.crc32(kind + body) & 0xFFFFFFFF != struct.unpack(">I", data[at + 8 + length:at + 12 + length])[0]:
            raise ToolError("PNG chunk %s has a bad checksum" % kind.decode("latin-1", "replace"))
        if kind == b"IHDR":
            if header is not None or length != 13:
                raise ToolError("bad PNG header")
            header = struct.unpack(">IIBBBBB", body)
            width, height, depth, ctype, comp, filt, interlace = header
            if not (0 < width <= MAX_IMAGE_SIDE and 0 < height <= MAX_IMAGE_SIDE
                    and width * height <= MAX_IMAGE_PIXELS):
                raise ToolError("PNG is %d x %d pixels; the limit is %d pixels a side and %d in all"
                                % (width, height, MAX_IMAGE_SIDE, MAX_IMAGE_PIXELS))
            if depth != 8:
                raise ToolError("PNG bit depth %d is not supported (use 8 bits a channel)" % depth)
            if ctype not in (0, 2):
                raise ToolError("PNG colour type %d is not supported (use greyscale or RGB without alpha or "
                                "palette)" % ctype)
            if interlace != 0:
                raise ToolError("interlaced PNG is not supported")
            if comp != 0 or filt != 0:
                raise ToolError("bad PNG header")
        elif kind == b"IDAT":
            if header is None:
                raise ToolError("PNG data before its header")
            idat.append(body)
            if sum(map(len, idat)) > MAX_IMAGE_FILE_BYTES:
                raise ToolError("PNG data is too large")
        elif kind == b"IEND":
            ended = True
        at += 12 + length
    if header is None or not idat:
        raise ToolError("PNG has no image data")
    width, height, _depth, ctype = header[0], header[1], header[2], header[3]
    channels = 1 if ctype == 0 else 3
    stride = width * channels
    expect = (stride + 1) * height
    inflater = zlib.decompressobj()
    try:
        raw = inflater.decompress(b"".join(idat), expect + 1)
    except zlib.error:
        raise ToolError("PNG image data is damaged") from None
    if len(raw) != expect:
        raise ToolError("PNG image data does not match its size")
    return width, height, channels, _unfilter(raw, width, height, channels)


def _unfilter(raw: bytes, width: int, height: int, bpp: int) -> bytes:
    stride = width * bpp
    out = bytearray()
    prev = bytearray(stride)
    at = 0
    for _ in range(height):
        ftype = raw[at]
        line = bytearray(raw[at + 1:at + 1 + stride])
        at += 1 + stride
        if ftype == 0:
            pass
        elif ftype == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[i] = (line[i] + pred) & 0xFF
        else:
            raise ToolError("PNG uses an unknown row filter")
        out += line
        prev = line
    return bytes(out)


# -- gen-assets ---------------------------------------------------------------------------------------


def cmd_gen_assets(args: argparse.Namespace) -> int:
    target = Path(args.dir)
    if target.exists() and not target.is_dir() or target.is_symlink():
        raise ToolError("%s exists and is not a folder" % target)
    written = write_assets(target, args.seed)
    for p in written:
        print("%-14s %6d bytes" % (p.name, p.stat().st_size))
    print("wrote %d files to %s" % (len(written), target))
    return 0


# -- heightmap-from-image -------------------------------------------------------------------------------


def heightmap_from_image(data: bytes, low: float, high: float) -> List[List[float]]:
    """A 256 x 256 grid of metres (``low`` for black, ``high`` for white) from PNG bytes.

    A different size is resampled bilinearly. Heights are rounded to the wire's 1/8 metre.
    """
    width, height, channels, pix = read_png(data)

    def grey(x: int, y: int) -> float:
        i = (y * width + x) * channels
        return pix[i] if channels == 1 else (pix[i] * 299 + pix[i + 1] * 587 + pix[i + 2] * 114) / 1000.0

    out = []
    for j in range(GRID):
        fy = j * (height - 1) / (GRID - 1)
        y0 = int(fy)
        y1 = min(y0 + 1, height - 1)
        ty = fy - y0
        row = []
        for i in range(GRID):
            fx = i * (width - 1) / (GRID - 1)
            x0 = int(fx)
            x1 = min(x0 + 1, width - 1)
            tx = fx - x0
            g = ((grey(x0, y0) * (1 - tx) + grey(x1, y0) * tx) * (1 - ty)
                 + (grey(x0, y1) * (1 - tx) + grey(x1, y1) * tx) * ty)
            row.append(round((low + (high - low) * g / 255.0) * 8.0) / 8.0)
        out.append(row)
    return out


def cmd_heightmap(args: argparse.Namespace) -> int:
    for name, v in (("--low", args.low), ("--high", args.high)):
        if not math.isfinite(v) or abs(v) > 4095:
            raise ToolError("%s must be a finite number of metres within 4095" % name)
    grid = heightmap_from_image(_read_file(Path(args.image), MAX_IMAGE_FILE_BYTES, "image"), args.low, args.high)
    if args.merge:
        try:
            world = json.loads(_read_file(Path(args.merge), MAX_FILE_BYTES, "world file").decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ToolError("the world file is not valid JSON: %s" % str(exc)[:100]) from None
        if not isinstance(world, dict) or not isinstance(world.get("terrain"), dict):
            raise ToolError("the world file has no terrain to replace")
        world["terrain"].pop("generator", None)
        world["terrain"]["heightmap"] = grid
        doc: Any = world
    else:
        doc = {"heightmap": grid}
    text = json.dumps(doc, separators=(",", ":"))
    if args.merge:
        try:
            parse_world3d(text)
        except World3DError as exc:
            raise ToolError("the merged world does not load: %s" % exc) from None
    _write_file(Path(args.out), (text + "\n").encode("utf-8"))
    flat = [h for r in grid for h in r]
    print("wrote %s: 256 x 256 heights, %.3f .. %.3f m" % (args.out, min(flat), max(flat)))
    return 0


# -- validate ------------------------------------------------------------------------------------------


_EDITOR, _MATERIAL, _TEXTURE_MAP, _MAP_FILE, _MAIN = 0x3D3D, 0xAFFF, 0xA200, 0xA300, 0x4D4D


def shape_textures(data: bytes) -> Optional[List[str]]:
    """The texture file names a ``.3ds`` shape's materials name, or ``None`` if it is not readable."""
    def walk(begin: int, end: int, path: Tuple[int, ...], out: List[str]) -> None:
        at = begin
        while end - at >= 6:
            cid, length = struct.unpack("<HI", data[at:at + 6])
            if length < 6 or at + length > end:
                raise ValueError("chunk runs past its parent")
            sub = path + (cid,)
            if sub == (_MAIN, _EDITOR, _MATERIAL, _TEXTURE_MAP, _MAP_FILE):
                stop = data.find(b"\x00", at + 6, at + length)
                if stop > 0:
                    out.append(data[at + 6:stop].decode("latin-1"))
            elif sub in ((_MAIN,), (_MAIN, _EDITOR), (_MAIN, _EDITOR, _MATERIAL),
                         (_MAIN, _EDITOR, _MATERIAL, _TEXTURE_MAP)):
                walk(at + 6, at + length, sub, out)
            at += length

    out: List[str] = []
    try:
        if len(data) < 6 or struct.unpack("<H", data[:2])[0] != _MAIN:
            return None
        walk(0, len(data), (), out)
    except (ValueError, struct.error):
        return None
    return out


def _served_index(root: Path) -> Dict[str, Path]:
    from ..filesystem import FileSystem
    names = [n for n in FileSystem.CLIENT_FILE_DIRS] + [FileSystem.ASSETS_3D_DIR]
    index: Dict[str, Path] = {}
    for name in names:
        base = root / name
        if not base.is_dir():
            continue
        for dirpath, _dirs, files in os.walk(base):
            for f in sorted(files):
                index.setdefault(f.lower(), Path(dirpath) / f)
    return index


def _stem(name: str) -> str:
    base = name.strip().lower()
    for ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tga", ".dds"):
        if base.endswith(ext):
            return base[:-len(ext)]
    return base


def _weapon_names(folder: Path) -> Dict[str, Path]:
    """Lower-case weapon name -> file, for the weapon files (GRAWP001 header, REALNAME line) in ``folder``."""
    from ..gs2 import parse_weapon_file
    out: Dict[str, Path] = {}
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("weapon*.txt"))[:4096]:
        try:
            parsed = parse_weapon_file(_read_file(path, 1 << 20, "weapon file").decode("latin-1"))
        except ToolError:
            continue
        if parsed is not None:
            out.setdefault(parsed[0].lower(), path)
    return out


def cmd_validate(args: argparse.Namespace) -> int:
    path = Path(args.world)
    try:
        d = load_world3d(path)
    except World3DError as exc:
        print("INVALID: %s" % exc)
        return 1
    sc = d.scene
    print("world: %s" % path)
    t = sc.terrain
    if t is not None:
        flat = [h for row in t.heights for h in row]
        print("terrain: %d x %d squares of %d m (%d m across), heights %.1f .. %.1f m, repeat %s"
              % (GRID, GRID, t.square_size, GRID * t.square_size, min(flat), max(flat), t.repeat))
        counts = [0] * len(t.material_names)
        if t.materials is not None:
            for row in t.materials:
                for m in row:
                    counts[m] += 1
        else:
            counts[0] = GRID * GRID
        print("materials: " + ", ".join("%s %d" % (n, c) for n, c in zip(t.material_names, counts)))
    else:
        print("terrain: none")
    print("sun: %s; sky: %s" % ("yes" if sc.sun else "default", sc.sky.textures if sc.sky else "none"))
    kinds: Dict[str, int] = {}
    for o in sc.objects:
        kinds[o.shape or "(box)"] = kinds.get(o.shape or "(box)", 0) + 1
    print("objects: %d (%s)" % (len(sc.objects), ", ".join("%s x%d" % kv for kv in sorted(kinds.items()))))
    for k in sc.waters:
        print("water: %s, %g x %g m at (%.1f, %.1f), surface %.1f m, depth %g m, textures %s"
              % (k.name, k.extent[0], k.extent[1], k.position[0], k.position[1], k.surface_height, k.extent[2],
                 ", ".join(n for n in k.textures if n) or "(none)"))
    for k in sc.replicators:
        print("replicator: %s %s, box x %d..%d y %d..%d z %d..%d, radius %d, %d..%d a cell, textures/shapes %s"
              % (k.name, k.kind, k.box_min[0], k.box_max[0], k.box_min[1], k.box_max[1], k.box_min[2], k.box_max[2],
                 k.radius, k.min_objects, k.max_objects, k.shape_files))
    print("weapons3d: %s" % (", ".join(d.weapons3d) or "(none)"))
    print("spawn: %.1f, %.1f, %.1f; camera offset %s; player shape: %s"
          % (*sc.spawn, tuple(sc.camera_offset), sc.player_shape or "(none)"))
    if args.root:
        root = Path(args.root)
    else:
        root = path.resolve().parent.parent if path.resolve().parent.name == "config" else path.resolve().parent
    index = _served_index(root)
    print("served folders under %s: %d files" % (root, len(index)))
    missing = 0

    def need_shape(name: str, who: str) -> None:
        nonlocal missing
        hit = index.get(name.lower())
        if hit is None:
            missing += 1
            print("  MISSING shape %s (%s)" % (name, who))
            return
        if name.lower().endswith(".3ds"):
            tex = shape_textures(hit.read_bytes()[:8 << 20])
            if tex is None:
                missing += 1
                print("  UNREADABLE shape %s (%s)" % (name, who))
            for tn in tex or []:
                need_texture(tn, "used by %s" % name)

    def need_texture(name: str, who: str) -> None:
        nonlocal missing
        stem = _stem(name)
        if not stem or any((stem + e) in index for e in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tga", ".dds")):
            return
        key = "tex:" + stem
        if key in reported:
            return
        reported.add(key)
        missing += 1
        print("  MISSING texture %s (%s)" % (stem, who))

    reported: set = set()
    for o in sc.objects:
        if o.shape:
            need_shape(o.shape, 'object "%s"' % o.name)
        if o.skin:
            need_texture(o.skin, 'skin of "%s"' % o.name)
    if sc.player_shape:
        need_shape(sc.player_shape, "playershape")
    if t is not None:
        for n in t.material_names:
            need_texture(n, "terrain material")
    if sc.sky is not None:
        for n in sc.sky.textures.split(","):
            if n:
                need_texture(n, "sky")
    for k in sc.waters:
        for n in (*k.textures, *k.submerge_textures):
            if n:
                need_texture(n, 'water "%s"' % k.name)
    for k in sc.replicators:
        for n in k.shape_files.split(","):
            if n.strip():
                if k.kind == "DynamicShapeReplicator":
                    need_shape(n.strip(), 'replicator "%s"' % k.name)
                else:
                    need_texture(n.strip(), 'replicator "%s"' % k.name)
    # weapons3d: each name must be a weapon file the server would load from <root>/weapons.
    weapons = _weapon_names(root / "weapons")
    for n in d.weapons3d:
        if n.lower() not in weapons:
            missing += 1
            print("  MISSING weapon %s (weapons3d; no weapon file in %s names it)" % (n, root / "weapons"))
    print("missing or unreadable files: %d" % missing)
    return 2 if missing and args.strict else 0


# -- convert-world ---------------------------------------------------------------------------------------


def _floats(tokens: Sequence[str], n: int, what: str) -> List[float]:
    if len(tokens) < n:
        raise ToolError("%s needs %d numbers" % (what, n))
    try:
        vals = [float(t) for t in tokens[:n]]
    except ValueError:
        raise ToolError("%s has a value that is not a number" % what) from None
    if not all(math.isfinite(v) for v in vals):
        raise ToolError("%s has a non-finite number" % what)
    return vals


def _clean(text: str, limit: int = 40) -> str:
    """Printable ASCII only, cut short: input text is echoed in messages."""
    out = "".join(c if " " <= c <= "~" else "?" for c in str(text))
    return out if len(out) <= limit else out[:limit] + "..."


def _check(**fragment: Any) -> None:
    """Raise :class:`World3DError` unless the world loader accepts this fragment next to a valid spawn."""
    parse_world3d(json.dumps(dict({"spawn": [0, 0, 0]}, **fragment)))


def _bare(name: str) -> str:
    return name.replace("\\", "/").rsplit("/", 1)[-1]


def convert_world_text(text: str) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """``(world, notes, dropped)``: the world in our format, what was changed, what was left out."""
    world: Dict[str, Any] = {}
    objects: List[Dict[str, Any]] = []
    names: set = set()
    notes: List[str] = []
    dropped: List[str] = []
    lines = text.splitlines()
    if len(lines) > MAX_TEXT_LINES:
        raise ToolError("the file has more than %d lines" % MAX_TEXT_LINES)
    for number, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        tok = line.split()
        key, rest = tok[0].lower(), tok[1:]
        where = "line %d" % number
        try:
            if key == "object":
                if len(rest) < 5:
                    raise ToolError("object needs a name, a shape and x y z")
                name, shape = rest[0], _bare(rest[1])
                if shape != rest[1]:
                    notes.append("%s: shape folder dropped from %s" % (where, _clean(rest[1])))
                x, y, z = _floats(rest[2:], 3, "position")
                entry: Dict[str, Any] = {"name": name, "shape": shape, "position": [x, y, z]}
                if len(rest) >= 9:
                    entry["rotation"] = _floats(rest[5:], 4, "rotation")
                if len(rest) >= 12:
                    entry["scale"] = _floats(rest[9:], 3, "scale")
                if name.lower() in names:
                    raise ToolError("object name %s is used twice" % _clean(name))
                if len(objects) >= MAX_OBJECTS:
                    raise ToolError("more than %d objects" % MAX_OBJECTS)
                parse_world3d(json.dumps({"spawn": [0, 0, 0], "objects": [entry]}))     # per-line check
                names.add(name.lower())
                objects.append(entry)
            elif key == "sun":
                v = _floats(rest, 11, "sun")
                sun = {"direction": v[0:3], "color": v[3:7], "ambient": v[7:11]}
                _check(sun=sun)
                world["sun"] = sun
            elif key == "sky":
                if not rest:
                    raise ToolError("sky needs its textures")
                faces = rest[0].split(",")
                if len(faces) != 6:
                    raise ToolError("sky needs six comma separated textures")
                sky = dict(world.get("sky", {}))
                sky["textures"] = [_bare(f) for f in faces]
                if len(rest) >= 2:
                    sky["visibledistance"] = _floats(rest[1:], 1, "sky distance")[0]
                if len(rest) >= 5:
                    sky["fogcolor"] = _floats(rest[2:], 3, "sky fog")
                _check(sky=sky)
                world["sky"] = sky
            elif key == "skyoptions":
                v = _floats(rest, 6, "skyoptions")
                sky = dict(world.get("sky", {}), solidcolor=v[3:6])
                _check(sky=sky)
                world["sky"] = sky
                notes.append("%s: skyoptions switches %g %g %g not carried (colour kept)" % (where, *v[0:3]))
            elif key == "playershape":
                if not rest:
                    raise ToolError("playershape needs a file")
                _check(playershape=_bare(rest[0]))
                world["playershape"] = _bare(rest[0])
            elif key == "spawn":
                spawn = _floats(rest, 3, "spawn")
                _check(spawn=spawn)
                world["spawn"] = spawn
            elif key == "camera":
                camera = _floats(rest, 3, "camera")
                _check(camera=camera)
                world["camera"] = camera
                if len(rest) > 3:
                    notes.append("%s: camera rotation dropped (our camera faces the player)" % where)
            else:
                dropped.append("%s: %s (no equivalent)" % (where, _clean(key)))
                continue
        except ToolError as exc:
            dropped.append("%s: %s - %s" % (where, _clean(key), _clean(exc, 120)))
        except World3DError as exc:
            dropped.append("%s: %s - %s" % (where, _clean(key), _clean(exc, 120)))
    if "spawn" not in world:
        world["spawn"] = [0.0, 0.0, 1.0]
        notes.append("no spawn line: spawn set to 0 0 1")
    if objects:
        world["objects"] = objects
    return world, notes, dropped


def cmd_convert(args: argparse.Namespace) -> int:
    data = _read_file(Path(args.input), MAX_TEXT_BYTES, "world file")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    world, notes, dropped = convert_world_text(text)
    out_text = json.dumps(world, indent=2) + "\n"
    try:
        parse_world3d(out_text)
    except World3DError as exc:
        raise ToolError("the converted world does not load: %s" % exc) from None
    _write_file(Path(args.out), out_text.encode("utf-8"))
    print("wrote %s: %d objects" % (args.out, len(world.get("objects", []))))
    for n in notes:
        print("note: " + n)
    print("dropped %d lines" % len(dropped))
    for d in dropped[:MAX_LISTED]:
        print("  dropped " + d)
    if len(dropped) > MAX_LISTED:
        print("  ... and %d more" % (len(dropped) - MAX_LISTED))
    return 0


def cmd_derive(args: argparse.Namespace) -> int:
    """Derive the 3D world from the 2D tiles of a server folder and dump it as JSON."""
    from types import SimpleNamespace
    from ..config import ServerConfig
    from ..world import World
    from .derive import DeriveError, plan_for, load_input, derive, world_text
    from .derive_cache import load_derived
    from .config3d import parse_world3d
    root = Path(args.server)
    if not (root / "config" / "serveroptions.txt").is_file():
        raise ToolError("%s has no config/serveroptions.txt" % root)
    config = ServerConfig.from_server_dir(str(root))
    if args.source:
        config.world3dsource = args.source
    if args.window:
        config.world3dwindow = args.window
    if config.world3dsource.strip().lower() == "file":
        raise ToolError("world3dsource is file: pass --source gmap:<name> or level:<name>, or set it in the options")
    world = World(SimpleNamespace(config=config))
    for gmap_name in config.gmaps:
        path = Path(config.levels_dir) / gmap_name
        if path.is_file():
            world.load_gmap(str(path))
    try:
        if args.cache:
            loaded = load_derived(config, world)
            definition, d, hit, seconds = loaded.definition, loaded.derived, loaded.cache_hit, loaded.seconds
            text = loaded.path.read_text(encoding="utf-8") if loaded.path is not None else (
                world_text(d) if d is not None else None)
        else:
            plan = plan_for(config, world)
            d = derive(load_input(plan, config, world))
            text = world_text(d)
            definition, hit, seconds = parse_world3d(text), False, d.seconds
    except (DeriveError, World3DError) as exc:
        raise ToolError(str(exc)) from None
    if args.out:
        if text is None:
            raise ToolError("nothing to write: the derived world was not cached; pass --no-cache")
        _write_file(Path(args.out), text.encode("utf-8"))
    sc = definition.scene
    flat = [h for row in sc.terrain.heights for h in row]
    counts = [0] * len(sc.terrain.material_names)
    for row in sc.terrain.materials:
        for m in row:
            counts[m] += 1
    print("source: %s   window: %s" % (config.world3dsource, d.window.spec() if d else "(cached)"))
    print("heights: %.3f .. %.3f m   water blocks: %d   spawn: %.2f, %.2f, %.2f"
          % (min(flat), max(flat), len(sc.waters), *sc.spawn))
    print("materials: " + ", ".join("%s %d" % (n, c) for n, c in zip(sc.terrain.material_names, counts)))
    print("time: %.3f s (%s)" % (seconds, "cache hit" if hit else "derived"))
    print("objects in the scene: %d" % len(sc.objects))
    if d is not None and d.cover is not None:
        c = d.cover
        print("ground cover: %d replicators over %d of %d usable 8 m cells; %d of %d grass tiles inside the boxes "
              "(%d near objects; %d usable cells left bare by the cap)"
              % (len(c.rects), c.covered_cells, c.usable_cells, c.covered_grass, c.grass_tiles,
                 c.object_tiles, c.dropped_for_cap))
    else:
        print("ground cover: %d replicators" % len(sc.replicators))
    if d is not None and d.object_report is not None:
        for line in d.object_report.lines():
            print(line)
    elif d is None:
        by_kind: dict = {}
        for o in sc.objects:
            kind = o.name.split(" ")[0].rstrip(":").lower()
            by_kind[kind] = by_kind.get(kind, 0) + 1
        print("objects by name (cache hit, so no derive report): "
              + ", ".join("%s %d" % kv for kv in sorted(by_kind.items())))
    if d is not None:
        for note in d.notes:
            print("note: " + note)
    return 0


# -- entry -----------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m pygserver.world3d.tools", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    a = sub.add_parser("gen-assets", help="write the generated textures and shapes into DIR")
    a.add_argument("dir")
    a.add_argument("--seed", type=int, default=1)
    a.set_defaults(fn=cmd_gen_assets)
    h = sub.add_parser("heightmap-from-image", help="a greyscale PNG to a world3d.json heightmap")
    h.add_argument("image")
    h.add_argument("--out", required=True)
    h.add_argument("--low", type=float, default=0.0, help="metres for black (default 0)")
    h.add_argument("--high", type=float, default=40.0, help="metres for white (default 40)")
    h.add_argument("--merge", help="a world file whose terrain heights are replaced; --out is the whole world")
    h.set_defaults(fn=cmd_heightmap)
    v = sub.add_parser("validate", help="load a world file and report what it holds and what is missing")
    v.add_argument("world")
    v.add_argument("--root", help="the server folder (default: the folder above config/)")
    v.add_argument("--strict", action="store_true", help="exit 2 when a named file is missing")
    v.set_defaults(fn=cmd_validate)
    c = sub.add_parser("convert-world", help="a third-party line based world file to world3d.json")
    c.add_argument("input")
    c.add_argument("--out", required=True)
    c.set_defaults(fn=cmd_convert)
    dv = sub.add_parser("derive", help="derive the 3D world from a server folder's 2D gmap and print a summary")
    dv.add_argument("server", help="the server folder (with config/serveroptions.txt)")
    dv.add_argument("--source", help="override world3dsource (gmap:<name> or level:<name>)")
    dv.add_argument("--window", help="override world3dwindow (gx0,gy0[,cols,rows])")
    dv.add_argument("--out", help="write the derived world as JSON here")
    dv.add_argument("--no-cache", dest="cache", action="store_false", help="derive without the cache (default: use it)")
    dv.set_defaults(fn=cmd_derive)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except ToolError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
