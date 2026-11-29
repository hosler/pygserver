"""pygserver's 3D side: a 3D client links over UDP (game port + 1) to the world in ``world3d.json``.

Off unless the server options say ``enable3d = true``; the reference server has no 3D support,
so all of this is our own extension. See :mod:`.world3d` (sessions and relay), :mod:`.udp` (the
endpoint and its guards), :mod:`.config3d` (the world file) and :mod:`.textchannel`.

Nothing here imports ``reborn_protocol.link3d`` at package import: the 2D server paths only call
:func:`active_world3d`, so a server with 3D off never loads the link code.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

__all__ = ["active_world3d", "load_for_server"]


def active_world3d(server: Any) -> Optional[Any]:
    """The server's running 3D world, or ``None`` (always ``None`` with ``enable3d`` off)."""
    if getattr(server, "enable3d", False) is not True:
        return None
    return getattr(server, "world3d", None)


def load_for_server(server: Any) -> Optional[Any]:
    """The server's 3D world when ``enable3d`` is on and the world file loads, else ``None``
    (an error is logged and the server runs without its 3D side)."""
    config = server.config
    if not getattr(config, "enable3d", False):
        return None
    from .config3d import World3DError, load_world3d
    from .world3d import World3D
    path = config.resolve_world3d_path()
    if path is None:
        logger.error("enable3d: world3dfile %r is not a file inside the server directory; 3D is off",
                     config.world3dfile)
        return None
    try:
        definition = load_world3d(path)
    except World3DError as exc:
        logger.error("enable3d: %s: %s; 3D is off", path, exc)
        return None
    logger.info("3D world loaded from %s (%d objects)", path, len(definition.scene.objects))
    return World3D(server, definition)


MAX_LISTED_MISSING = 10


def warn_missing_assets(server: Any, scene: Any) -> None:
    """One warning when the world names shapes or textures no public folder can serve (a server
    directory without its own ``assets3d/``), with the command that generates them."""
    filesystem = getattr(server, "filesystem", None)
    if filesystem is None:
        return
    missing = filesystem.missing_3d_files(scene)
    if not missing:
        return
    shown = ", ".join(missing[:MAX_LISTED_MISSING])
    if len(missing) > MAX_LISTED_MISSING:
        shown += ", ... (%d more)" % (len(missing) - MAX_LISTED_MISSING)
    logger.warning("enable3d: %d file(s) the 3D world names cannot be served: %s. To create them run: "
                   "python -m pygserver.world3d.tools gen-assets %s",
                   len(missing), shown, filesystem.base_path / filesystem.ASSETS_3D_DIR)
