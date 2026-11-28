"""
pygserver.world - World and GMAP management

Handles the game world, including GMAP support for large
multi-level maps.
"""

import logging
import os
import shutil
import tempfile
from typing import TYPE_CHECKING, Optional, Dict, Tuple, List
from pathlib import Path

from reborn_protocol import coords

from .filesystem import FileSystem
from .level import Level, LevelManager, file_mod_time
from .level_cache import reset_for_all_players

if TYPE_CHECKING:
    from .server import GameServer

logger = logging.getLogger(__name__)


class GMap:
    """
    Represents a GMAP (Grid Map) - a large map composed of multiple levels.

    GMAP files define how individual levels are arranged in a grid.
    """

    def __init__(self, name: str):
        self.name = name
        self.width = 0  # Grid width in levels
        self.height = 0  # Grid height in levels

        # Grid of level names: grid[(gx, gy)] = level_name
        self.grid: Dict[Tuple[int, int], str] = {}

        # Map image (minimap)
        self.image: Optional[str] = None

    @classmethod
    def load(cls, file_path: str) -> 'GMap':
        """
        Load a GMAP file.

        GMAP format:
        WIDTH <n>
        HEIGHT <n>
        MAPIMG <image>
        LEVELNAMES
        level1.nw
        level2.nw
        ...
        LEVELNAMES END
        """
        path = Path(file_path)
        gmap = cls(path.stem)

        try:
            with open(file_path, 'r') as f:
                content = f.read()

            lines = content.split('\n')
            in_levelnames = False
            level_index = 0

            for line in lines:
                line = line.strip()
                if not line:
                    continue

                if line.startswith('WIDTH'):
                    parts = line.split()
                    if len(parts) >= 2:
                        gmap.width = int(parts[1])

                elif line.startswith('HEIGHT'):
                    parts = line.split()
                    if len(parts) >= 2:
                        gmap.height = int(parts[1])

                elif line.startswith('MAPIMG'):
                    parts = line.split(None, 1)
                    if len(parts) >= 2:
                        gmap.image = parts[1]

                elif line == 'LEVELNAMES':
                    in_levelnames = True
                    level_index = 0

                elif line in ('LEVELNAMESEND', 'LEVELNAMES END'):
                    in_levelnames = False

                elif in_levelnames and gmap.width > 0:
                    # A LEVELNAMES line holds one or more comma-separated, quoted
                    # level names, e.g. "chicken4.nw","chicken5.nw","chicken6.nw",
                    # laid out left-to-right then top-to-bottom across the grid.
                    for token in line.split(','):
                        token = token.strip().strip('"').strip()
                        if not token:
                            continue
                        gx = level_index % gmap.width
                        gy = level_index // gmap.width
                        gmap.grid[(gx, gy)] = token
                        level_index += 1

            logger.debug(f"Loaded GMAP {gmap.name}: {gmap.width}x{gmap.height}")

        except Exception as e:
            logger.error(f"Error loading GMAP {file_path}: {e}")

        return gmap

    def get_level_at(self, gx: int, gy: int) -> Optional[str]:
        """Get level name at grid position."""
        return self.grid.get((gx, gy))

    def find_level(self, level_name: str) -> Optional[Tuple[int, int]]:
        """Find grid position of a level."""
        for pos, name in self.grid.items():
            if name == level_name:
                return pos
        return None

    def world_to_local(self, world_x: float, world_y: float) -> Tuple[float, float, int, int]:
        """
        Convert world coordinates to local level coordinates.

        Returns:
            (local_x, local_y, grid_x, grid_y)
        """
        local_x, local_y = coords.world_to_local(world_x, world_y)
        grid_x, grid_y = coords.segment_at(world_x, world_y)
        return (local_x, local_y, grid_x, grid_y)

    def local_to_world(self, local_x: float, local_y: float,
                       grid_x: int, grid_y: int) -> Tuple[float, float]:
        """
        Convert local level coordinates to world coordinates.

        Returns:
            (world_x, world_y)
        """
        return coords.local_to_world(local_x, local_y, grid_x, grid_y)


class World:
    """
    Manages the game world - levels and GMaps.

    Provides level lookup, GMAP coordinate translation, and world state.
    """

    def __init__(self, server: 'GameServer'):
        self.server = server
        self._level_manager = LevelManager(server.config.levels_dir)
        self._level_manager.world = self
        self._gmaps: Dict[str, GMap] = {}

    def add_level(self, level: Level):
        """Add a level to the world."""
        self._level_manager.add_level(level)

    def get_level(self, name: str) -> Optional[Level]:
        """
        Get a level by name.

        Args:
            name: Level filename (e.g., "onlinestartlocal.nw")

        Returns:
            Level instance, or None if not found
        """
        return self._level_manager.get_level(name)

    def get_loaded_level(self, name: str) -> Optional[Level]:
        """A level already in memory; never loads one from disk."""
        return self._level_manager.get_loaded_level(name)

    def add_gmap(self, gmap: GMap):
        """Add a GMAP to the world."""
        self._gmaps[gmap.name] = gmap

    def load_gmap(self, file_path: str) -> Optional[GMap]:
        """Load a GMAP file."""
        gmap = GMap.load(file_path)
        if gmap:
            self._gmaps[gmap.name] = gmap
        return gmap

    def get_gmap(self, name: str) -> Optional[GMap]:
        """Get a GMAP by name."""
        return self._gmaps.get(name)

    def get_gmap_for_level(self, level_name: str) -> Optional[Tuple[GMap, int, int]]:
        """
        Find the GMAP containing a level.

        Returns:
            Tuple of (gmap, grid_x, grid_y) or None
        """
        for gmap in self._gmaps.values():
            pos = gmap.find_level(level_name)
            # pos is a (grid_x, grid_y) tuple; `if pos:` is falsy for the
            # (0, 0) cell, silently dropping the .gmap announcement (and
            # PLO_PLAYERWARP2 gx/gy) for anyone warping into the top-left
            # segment. Compare against None instead.
            if pos is not None:
                return (gmap, pos[0], pos[1])
        return None

    def get_adjacent_levels(self, level_name: str) -> Dict[str, str]:
        """
        Get levels adjacent to a given level in its GMAP.

        Returns:
            Dict mapping direction ('n', 's', 'e', 'w') to level name
        """
        result = {}
        gmap_info = self.get_gmap_for_level(level_name)

        if gmap_info:
            gmap, gx, gy = gmap_info

            # North
            if gy > 0:
                north = gmap.get_level_at(gx, gy - 1)
                if north:
                    result['n'] = north

            # South
            if gy < gmap.height - 1:
                south = gmap.get_level_at(gx, gy + 1)
                if south:
                    result['s'] = south

            # East
            if gx < gmap.width - 1:
                east = gmap.get_level_at(gx + 1, gy)
                if east:
                    result['e'] = east

            # West
            if gx > 0:
                west = gmap.get_level_at(gx - 1, gy)
                if west:
                    result['w'] = west

        return result

    def get_all_levels(self) -> List[Level]:
        """Get all loaded levels."""
        return self._level_manager.get_all_levels()

    async def reload_level(self, name: str) -> Level:
        """Reload one cached level in place while retaining its players. The
        players' visited records are NOT reset here: the reference resets them
        after the occupants left (Level.cpp:962-963), so every caller follows
        with GameServer.resend_level."""
        level = self.get_level(name)
        if level is None:
            raise FileNotFoundError(f"level not found: {name}")
        if not level.file_path:
            raise ValueError(f"level has no file path: {name}")

        data = Path(level.file_path).read_bytes()
        replacement = Level(level.name)
        replacement.file_path = level.file_path
        manager = getattr(self, '_level_manager', None)
        replacement._parse_level_data(
            data, manager.has_level_file if manager is not None else None)

        if self.server.npc_manager:
            for npc in list(level.get_npcs()):
                if getattr(npc, 'file_defined', False):
                    # A live file-defined NPC disappears immediately when its
                    # definition is removed; runtime-created NPCs stay alive.
                    level.remove_npc(npc)
                    self.server.npc_manager._npcs.pop(npc.id, None)
        if self.server.item_manager:
            self.server.item_manager._chests.pop(level.name, None)
        if self.server.baddy_manager:
            self.server.baddy_manager._baddies.pop(level.name, None)

        level.mod_time = file_mod_time(level.file_path)
        level._tiles = replacement._tiles
        level._base_tiles = replacement._base_tiles
        level.board_layers = replacement.board_layers
        level.clear_board_changes()           # Level.cpp:656
        level.clear_script_tiles()            # Level.cpp:657-658
        level._links = replacement._links
        level._signs = replacement._signs
        level._chests = replacement._chests
        level._baddies = replacement._baddies
        level._npc_defs = replacement._npc_defs
        level.heights = replacement.heights
        level.links_checked = replacement.links_checked
        level._unsupported_features = replacement._unsupported_features
        await self.server._register_level_features(level)
        return level

    async def reload_levels(self) -> List[Level]:
        """Reload every cached level in place (`/updatelevelall`,
        RC_UPDATELEVELS). Level::reload (Level.cpp:863-996) deletes the NPCs,
        makes the players on the level leave, resets every player's record of
        it AFTER they left (:962-963), then warps them back in; that is
        GameServer.resend_level, which reload_level alone does not do."""
        reloaded = []
        for level in list(self.get_all_levels()):
            retired = tuple(npc.id for npc in level.get_npcs()
                            if getattr(npc, 'file_defined', False))
            fresh = await self.reload_level(level.name)
            await self.server.resend_level(fresh.name, retired_npc_ids=retired)
            reloaded.append(fresh)
        return reloaded

    # -- GS1 copylevel / deletelevel -------------------------------------------
    #
    # Every name goes through FileSystem.confined_level_file (the rules are
    # stated there). A refusal is logged and changes nothing.

    def copy_level_file(self, old_name: str, new_name: str) -> Optional[Path]:
        """fn_copylevel (GS1Commands.cpp:1062-1074, origin/beta4): the level
        file `old_name` (found case-insensitively, FileSystem::infoi) is
        copied beside itself as `new_name`, replacing a file already there.
        What is in memory is not copied: board changes never reach the file.

        Returns the written path, or None when nothing was done. A cached
        level read from the overwritten file must be reloaded; that is
        reload_level_file_users, which the caller schedules."""
        manager = self._level_manager
        source = manager.find_level_path_nocase(old_name) if isinstance(old_name, str) else None
        if source is None:
            logger.info("copylevel %r -> %r: no such level", old_name, new_name)
            return None
        source, why = FileSystem.confined_level_source(manager.levels_dir, source)
        if source is None:
            logger.warning("copylevel %r -> %r refused: source %s", old_name, new_name, why)
            return None
        target, why = FileSystem.confined_level_file(
            manager.levels_dir, source.parent, new_name, must_exist=False)
        if target is None:
            logger.warning("copylevel %r -> %r refused: %s", old_name, new_name, why)
            return None
        try:
            if target.exists() and os.path.samefile(source, target):
                logger.info("copylevel %r -> %r: same file", old_name, new_name)
                return None
        except OSError:
            pass
        # Written beside the target and renamed over it, so a link or a hard
        # link placed there later is replaced, never written through.
        temporary = None
        try:
            with open(source, 'rb') as reader, tempfile.NamedTemporaryFile(
                    mode='wb', dir=target.parent, prefix=f".{target.name}.",
                    suffix='.tmp', delete=False) as writer:
                temporary = Path(writer.name)
                shutil.copyfileobj(reader, writer)
                writer.flush()
                os.fsync(writer.fileno())
            shutil.copymode(source, temporary)
            os.replace(temporary, target)
        except OSError as error:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            logger.warning("copylevel %r -> %r failed: %s", old_name, new_name, error)
            return None
        manager.level_paths(refresh=True)
        logger.info("copylevel %s -> %s", source, target)
        return target

    async def reload_level_file_users(self, path: Path) -> None:
        """A level file was replaced: the reference's watcher reloads the
        cached level data (Server.Init.cpp:443-448, StaticLevelData::reload,
        Level.cpp:85-100), which reloads the level and sends it again to the
        players on it, as /updatelevel does (reload_levels)."""
        for level in self._level_manager.loaded_levels_for_file(path):
            retired = tuple(npc.id for npc in level.get_npcs()
                            if getattr(npc, 'file_defined', False))
            fresh = await self.reload_level(level.name)
            await self.server.resend_level(fresh.name, retired_npc_ids=retired)

    def delete_level_file(self, name: str) -> Optional[list]:
        """fn_deletelevel (GS1Commands.cpp:1107-1123, origin/beta4): the level
        named `name` (case-insensitively, as Server::getLoadedLevelNoHint
        looks levels up) has its file removed. The players on it are returned
        for warp_to_safe_place, which the reference runs before the removal
        (Server.cpp:1749-1770); the file goes first here, synchronously, so a
        later command of the same script sees it gone.

        The level then leaves the cache, as the reference's watcher erases a
        deleted level (Server.Init.cpp:438-442), and with it what the
        Level destructor clears (Level.cpp ~Level): its file NPCs (no packet,
        deleteNPC(npc, false)), ground items, chests and baddies; every
        player's record of it is reset, so a level of that name made later is
        new to all. A gmap segment stays in memory with its players, as the
        reference's gmap keeps its sub-level (only the segment's stub level
        is erased there), and only its file goes.

        Returns the occupants to move (possibly empty), or None when nothing
        was done."""
        manager = self._level_manager
        if not isinstance(name, str) or not FileSystem.is_bare_filename(name) \
                or not FileSystem.is_level_suffix(name):
            logger.warning("deletelevel %r refused: not a plain level file name", name)
            return None
        path = manager.find_level_path_nocase(name)
        if path is None:
            logger.info("deletelevel %r: no such level", name)
            return None
        target, why = FileSystem.confined_level_file(
            manager.levels_dir, path.parent, path.name, must_exist=True)
        if target is None:
            logger.warning("deletelevel %r refused: %s", name, why)
            return None
        # GS1Commands.cpp:1115: nothing happens unless the level loads
        # (Server::getLoadedLevelNoHint).
        if self.get_level(path.name) is None:
            logger.info("deletelevel %r: the level does not load", name)
            return None
        levels = manager.loaded_levels_for_file(target)
        try:
            target.unlink()
        except OSError as error:
            logger.warning("deletelevel %r failed: %s", name, error)
            return None
        logger.info("deletelevel %s", target)
        occupants = []
        for level in levels:
            if self.get_gmap_for_level(level.name) is not None:
                continue
            occupants += [player for player in self.server.get_players_on_level(level.name)
                          if player not in occupants]
            self._discard_level(level)
        manager.level_paths(refresh=True)
        return occupants

    def _discard_level(self, level: Level) -> None:
        server = self.server
        npcs = getattr(server, 'npc_manager', None)
        for npc in list(level.get_npcs()):
            if getattr(npc, 'file_defined', False):
                level.remove_npc(npc)
                if npcs is not None:
                    npcs._npcs.pop(npc.id, None)
        items = getattr(server, 'item_manager', None)
        if items is not None:
            items._chests.pop(level.name, None)
            items._items.pop(level.name, None)
        baddies = getattr(server, 'baddy_manager', None)
        if baddies is not None:
            baddies._baddies.pop(level.name, None)
        self._level_manager.forget_level(level)
        reset_for_all_players(server, level.name)

    async def warp_to_safe_place(self, player, avoid: Optional[str] = None) -> bool:
        """Server::warpPlayerToSafePlace (Server.cpp:1749-1770): the
        `unstickmelevel` at `unstickmex`, `unstickmey` (Server.h:120-121,
        defaults onlinestartlocal.nw, 30, 30.5); failing that the default
        account's level, which is the start level here; failing both the
        player is disconnected.

        Divergence: a level named `avoid` (the one being deleted) is not a
        safe place here; the reference does not check, and would warp the
        players into a level whose file is about to go."""
        config = self.server.config
        places = (
            (getattr(config, 'unstickmelevel', 'onlinestartlocal.nw'),
             getattr(config, 'unstickmex', 30.0), getattr(config, 'unstickmey', 30.5)),
            (getattr(config, 'start_level', ''),
             getattr(config, 'start_x', 30.0), getattr(config, 'start_y', 30.5)),
        )
        for level_name, x, y in places:
            if not level_name or (avoid is not None and level_name.lower() == avoid.lower()):
                continue
            if self.get_level(level_name) is None:
                continue
            await player.warp(level_name, float(x), float(y))
            return True
        await player.disconnect("Could not warp the player to a safe level.")
        return False
