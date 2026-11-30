"""
pygserver.example_weapons - the serverside half of pygserver's own example weapons.

An example weapon's file holds only its GS2 clientside script; what the server does when the
weapon's client script sends `triggerserver("weapon", <name>, ...)` is a small Python handler
here, so no GS1 half has to ride in the weapon file. `Server.handle_trigger_action` consults
`python_weapon_handler` for `serverside,<weapon>,...` before the weapon's GS1 runtime. A handler
exists only while the running world lists its weapon in `weapons3d`, so a server that does not
serve the weapon does not answer for it.

This is not the reference's behaviour (the reference runs a weapon's own serverside script);
it is pygserver's way to keep an example's server side in Python.
"""

import logging
from typing import Awaitable, Callable, Dict, List, Optional

from .gs2 import to_csv
from .protocol.packets import build_trigger_action
from .world3d import active_world3d

logger = logging.getLogger(__name__)

# The fixed answer to the GuiDemo3D button; the press parameters are never echoed.
GUIDEMO_REPLY = "server answered"

Handler = Callable[[object, object, List[str]], Awaitable[None]]


async def send_weapon_trigger(server, player, weapon: str, text: str) -> None:
    """A clientside trigger action for `weapon` to one player: PLO_TRIGGERACTION carrying
    `clientside,<weapon>,<text>` (GS1Commands.cpp:3635 sends it to the source player only), which
    the client delivers to that weapon as onActionClientSide(text). A 3D link of the player gets
    the same as a server trigger line on the text channel."""
    await player.send_raw(build_trigger_action(0, 0, 0, 0, to_csv(["clientside", weapon, text])))
    world3d = active_world3d(server)
    if world3d is not None:
        world3d.mirror_trigger(player, weapon, "weapon", "clientside", text)


async def _guidemo_press(server, player, params: List[str]) -> None:
    await send_weapon_trigger(server, player, "GuiDemo3D", GUIDEMO_REPLY)


_HANDLERS: Dict[str, Handler] = {"guidemo3d": _guidemo_press}


def python_weapon_handler(server, weapon: str) -> Optional[Handler]:
    """The Python handler for `serverside,<weapon>` when the running 3D world lists the weapon."""
    handler = _HANDLERS.get(weapon.strip().lower())
    world3d = active_world3d(server)
    if handler is None or world3d is None:
        return None
    listed = {name.lower() for name in world3d.definition.weapons3d}
    return handler if weapon.strip().lower() in listed else None
