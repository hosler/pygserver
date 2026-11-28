"""
pygserver.world - World and GMAP management

Handles the game world, including GMAP support for large
multi-level maps.
"""

import logging
from typing import TYPE_CHECKING, Optional, Dict, Tuple, List
from pathlib import Path

from reborn_protocol import coords

from .level import Level, LevelManager, file_mod_time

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
        replacement._parse_level_data(data)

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
