"""A 3D weapon is delivered over the 3D link only: after a full 3D session the saved account file has no
trace of it, of a flag it set, or of an announcement (real Player, real AccountManager)."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("reborn_protocol.link3d")

from pygserver.world3d.config3d import parse_world3d  # noqa: E402

from .test_account_save_gate import (world, run_session, login_bytes, stored)  # noqa: E402,F401
from .test_world3d import FLAT_WORLD  # noqa: E402


async def test_the_saved_account_has_no_trace_of_a_3d_weapon(world):
    server, manager, path = world
    d = parse_world3d(json.dumps(dict(FLAT_WORLD, weapons3d=["DayNight3D"])))
    server.enable3d = True
    server.world3d = SimpleNamespace(definition=d, remember_login=lambda *a: None,
                                     player_left=lambda p: None)
    gs2 = SimpleNamespace(get_weapon=lambda n: SimpleNamespace(name="DayNight3D", bytecode=b"x", mod_time=1.0),
                          announce_weapons=AsyncMock(), announce_weapon=AsyncMock())
    server.gs2_manager = gs2
    player = await run_session(server, manager, [login_bytes("victim", 5)])
    data = stored(path)
    assert data["weapons"] == ["Bow"]
    text = path.read_text().lower()
    assert "daynight3d" not in text
    gs2.announce_weapon.assert_not_awaited()
