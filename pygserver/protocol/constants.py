"""
pygserver.protocol.constants - Packet IDs and property constants

This module re-exports from the shared reborn_protocol library.
Import from here for backwards compatibility.
"""

# PlayerProp::GRALATS2 (83, PropertyNumeric<GBYTE5>; PlayerProps.h:112,
# Player.h:786): the gralat count up to 999,999,999. reborn_protocol still
# names the id UNKNOWN83 (same GBYTE5 width).
PLPROP_GRALATS2 = 83
GRALATS_MAX = 999_999_999

# Re-export all constants from shared library
from reborn_protocol.constants import (
    PLI,
    PLO,
    PLPROP,
    NPCPROP,
    BDPROP,
    BDMODE,
    LevelItemType,
    PLTYPE,
    PLSTATUS,
    PLFLAG,
    PLPERM,
    NPCVISFLAG,
    NPCBLOCKFLAG,
    PLPROP_COUNT,
    NPCPROP_COUNT,
    BDPROP_COUNT,
    BDMODE_COUNT,
)

__all__ = [
    "PLPROP_GRALATS2",
    "GRALATS_MAX",
    "PLI",
    "PLO",
    "PLPROP",
    "NPCPROP",
    "BDPROP",
    "BDMODE",
    "LevelItemType",
    "PLTYPE",
    "PLSTATUS",
    "PLFLAG",
    "PLPERM",
    "NPCVISFLAG",
    "NPCBLOCKFLAG",
    "PLPROP_COUNT",
    "NPCPROP_COUNT",
    "BDPROP_COUNT",
    "BDMODE_COUNT",
]


# Note: PLPROP.HEADIMAGE = 11 (HEADGIF in GServer), PLPROP.BODYIMAGE = 35
# PLPROP.SPRITE (17) contains direction in lower 2 bits
