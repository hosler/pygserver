"""
pygserver.level_cache - the per-player record of levels left this session

The reference keeps, per client, the time it last left or saw each level
(PlayerClient::m_cachedStaticLevels / m_cachedDynamicLevels,
GServer-v2 server/include/player/PlayerClient.h:231-232). Despite the
`lastEnteredTime` name, entering writes nothing: leaving writes both
(PlayerClient::leaveSubLevel, PlayerClient.cpp:1466-1479), an answered
PLI_ADJACENTLEVEL writes the static one and PLI_ENTERLEVEL the dynamic one.
They answer two questions:

- static: the cache time a link warp hands on, and on a newmain server
  whether the board must go regardless (PlayerClient.cpp:1493-1497);
- dynamic: "what changed since the player left?" NPC props and move-queue
  entries stamped at or after that time go out (Level.cpp:1446-1481).

pygserver loads one Level per level file, a gmap segment included, so both
records are keyed by level name. The record lives as long as the
connection (cleared in Player._cleanup, PlayerClient.cpp:184-185) and is reset
for every player when the level is reloaded (Level.cpp:952-970).
"""

import time
from typing import Dict, Optional


def clock() -> float:
    """The time stamped into the record, NPC props and moves: wall-clock
    seconds with sub-second precision, like the reference's per-frame
    system_clock (Server.cpp:358). Tests replace this module attribute."""
    return time.time()


class VisitedLevels:
    """Level name -> when the player last left or was marked as having seen
    it, kept twice as the reference keeps it (PlayerClient.h:231-232):

    - static (board, links, signs): written on leave and on an answered
      PLI_ADJACENTLEVEL (cacheStaticLevelAsSeen, PlayerClientPackets.cpp:1017,
      1027); read for a link warp's cache time and the newmain board rule;
    - dynamic (NPCs, board changes): written on leave and by PLI_ENTERLEVEL
      for the segment and its eight neighbours (cacheDynamicLevelAsSeen,
      PlayerClientPackets.cpp:1468-1483); read as the NPC cutoff.

    The reference keys the dynamic record by player group as well; pygserver
    has no group maps, so the one record is the reference's "" group."""

    def __init__(self):
        self._static: Dict[str, float] = {}
        self._dynamic: Dict[str, float] = {}

    def record_leave(self, level_name: str, when: Optional[float] = None) -> float:
        """leaveSubLevel (PlayerClient.cpp:1466-1479): both records."""
        when = clock() if when is None else when
        self._static[level_name] = when
        self._dynamic[level_name] = when
        return when

    def record_static(self, level_name: str, when: Optional[float] = None) -> float:
        when = clock() if when is None else when
        self._static[level_name] = when
        return when

    def record_dynamic(self, level_name: str, when: Optional[float] = None) -> float:
        when = clock() if when is None else when
        self._dynamic[level_name] = when
        return when

    def left_at(self, level_name: str) -> Optional[float]:
        """The static record (getLevelLastEnteredTime(StaticLevelData*),
        PlayerClient.cpp:1688-1705), None if there is none."""
        return self._static.get(level_name)

    static_at = left_at

    def dynamic_at(self, level_name: str) -> Optional[float]:
        """The dynamic record (getLevelLastEnteredTime(SubLevel*),
        PlayerClient.cpp:1707-1728)."""
        return self._dynamic.get(level_name)

    def visited(self, level_name: str) -> bool:
        return level_name in self._static

    def reset(self, level_name: str) -> None:
        """Forget one level (resetLevelCache, PlayerClient.cpp:1730-1762)."""
        self._static.pop(level_name, None)
        self._dynamic.pop(level_name, None)

    def clear(self) -> None:
        self._static.clear()
        self._dynamic.clear()


def reset_for_all_players(server, level_name: str) -> None:
    """A reloaded level is new to every client on the server
    (Level::reload, Level.cpp:962-968)."""
    for player in list(getattr(server, 'players', {}).values()):
        record = getattr(player, 'visited_levels', None)
        if record is not None:
            record.reset(level_name)
