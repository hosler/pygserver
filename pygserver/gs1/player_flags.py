"""GS1 writes to the player's persistent, owner-synchronized client flags."""

from reborn_protocol.gs1.runtime import UNSET, VarStore
from reborn_protocol.gs1.values import to_str

from ..protocol.packets import build_flag_del, build_flag_set


def flag_table(player) -> dict:
    """The persistent bare/`client.` flag dict of `player` (None -> a scratch dict)."""
    if player is None:
        return {}
    table = getattr(player, "flags", None)
    if table is None:
        table = getattr(player, "_gs1_flags", None)
        if table is None:
            table = {}
            try:
                player._gs1_flags = table
            except Exception:
                pass
    return table


class PlayerVarStore(VarStore):
    def __init__(self, player, **kwargs):
        super().__init__(**kwargs)
        self.player = player

    def set(self, scope, key, value, index=None):
        super().set(scope, key, value, index)
        if scope == "client":
            stored = self.get(scope, key)
            if stored is not UNSET:
                self._send(build_flag_set(key, True if stored is True else to_str(stored)))
                self._mirror(key, True if stored is True else to_str(stored))

    def unset(self, scope, key):
        super().unset(scope, key)
        if scope == "client":
            self._send(build_flag_del(key))
            self._mirror(key, None)

    def _mirror(self, key, value):
        """The same flag on the owner's 3D link, when it has one (world3d/textchannel.py)."""
        server = getattr(self.player, "server", None)
        if server is not None:
            from ..world3d import active_world3d
            world3d = active_world3d(server)
            if world3d is not None:
                world3d.mirror_flag(self.player, key, value)

    def _send(self, packet):
        # GServer-v2 Player.cpp:979-1012 sends server writes only to the owner, for both prefixes.
        sender = getattr(self.player, "send_raw", None)
        if sender is not None:
            from .execution import _schedule
            _schedule(sender(packet))
