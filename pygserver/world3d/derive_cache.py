"""The derived world cached under ``<server>/cache3d/``, keyed by what it was derived from.

The key is a sha256 over the derive version, the source, the window, the start position, the
path tile ids, the map cells, and for every level in the window its tile-type table (by name and
digest) and its file bytes. A hit reads the file back through ``load_world3d``, which validates it
like any world file: the cache is never trusted, and a file that fails to load is derived again and
replaced. A hit does not run the derive and does not even parse the level files (it hashes their
bytes). The write is atomic (a temporary file in the same folder, then ``os.replace``).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Tuple

from .. import tiletypes
from . import derive
from .config3d import World3DDef, World3DError, load_world3d

logger = logging.getLogger(__name__)

CACHE_DIR = "cache3d"


@dataclass
class Loaded:
    definition: World3DDef
    cache_hit: bool
    seconds: float
    path: Optional[Path]
    derived: Optional[derive.Derived] = None


def _table_digest(tileset: int) -> str:
    table = tiletypes.TILE_TYPES_NW if tileset == tiletypes.TILESET_NEWFORMAT else tiletypes.TILE_TYPES
    return hashlib.sha256(table).hexdigest()


def level_file(world: Any, name: str) -> Optional[Path]:
    return world._level_manager.find_level_path(name)


def cache_key(plan: derive.Plan, config: Any, world: Any) -> Optional[str]:
    """The key, or None when an input has no file to hash (such a world is derived every time)."""
    h = hashlib.sha256()

    def add(*parts: Any) -> None:
        for p in parts:
            h.update(str(p).encode("utf-8", "surrogatepass") + b"\0")

    add("derive", derive.DERIVE_VERSION, plan.kind, plan.name, plan.window.spec(), plan.start,
        sorted(plan.path_tiles), plan.extent, bool(getattr(config, "world3dgrass", True)))
    for cell, name in sorted(plan.cells.items()):
        path = level_file(world, name)
        if path is None:
            return None
        try:
            data = path.read_bytes()
        except OSError:
            return None
        tileset = derive.tileset_of(config, name)
        add("cell", cell, name, tileset, _table_digest(tileset), len(data))
        h.update(hashlib.sha256(data).digest())
    return h.hexdigest()


def cache_path(config: Any, plan: derive.Plan, key: str) -> Optional[Path]:
    root = Path(config.base_dir)
    folder = root / CACHE_DIR
    if folder.is_symlink():
        return None
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", plan.name)[:60] or "world"
    return folder / ("%s-%s.world3d.json" % (safe, key[:32]))


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_derived(config: Any, world: Any, use_cache: bool = True) -> Loaded:
    """The derived world for the server's options: from the cache when the key matches, else derived
    (and cached). Raises ``DeriveError`` or ``World3DError``."""
    started = time.perf_counter()
    plan = derive.plan_for(config, world)
    key = cache_key(plan, config, world) if use_cache else None
    path = cache_path(config, plan, key) if key else None
    if path is not None and path.is_file():
        try:
            definition = load_world3d(path)
            return Loaded(definition, True, time.perf_counter() - started, path)
        except World3DError as exc:
            logger.warning("derived world cache %s is not usable (%s); deriving again", path, exc)
    inp = derive.load_input(plan, config, world)
    now = int(time.time())
    d = derive.derive(inp)
    text = derive.world_text(d)
    from .config3d import parse_world3d
    definition = parse_world3d(text, now)
    if path is not None:
        try:
            _write_atomic(path, text)
            os.utime(path, (now, now))
        except OSError as exc:
            logger.warning("derived world not cached at %s: %s", path, exc)
            path = None
    return Loaded(definition, False, time.perf_counter() - started, path, d)
