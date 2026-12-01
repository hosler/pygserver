"""The GuiDemo3D example weapon (weapons/weaponGuiDemo3D.txt): a pure GS2 clientside script that compiles,
and the example world lists it. Its serverside half is Python (pygserver/example_weapons.py): a button
press arrives as a `t weapon,...` text line, takes the real trigger handler, and the fixed answer goes to
the player as a clientside trigger action over TCP and as a server trigger line on the 3D text channel,
never as a flag, so the account keeps nothing."""
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import Link3D, TextChannelMessage, textproto  # noqa: E402

from pygserver.config import ServerConfig  # noqa: E402
from pygserver.protocol.constants import PLO  # noqa: E402
from pygserver.gs2 import GS2ScriptManager  # noqa: E402
from pygserver.npc import NPCManager  # noqa: E402
from pygserver.server import GameServer  # noqa: E402
from pygserver.world3d.config3d import load_world3d, parse_world3d  # noqa: E402
from pygserver.world3d.udp import Endpoint3D  # noqa: E402
from pygserver.world3d.world3d import World3D  # noqa: E402

from .test_world3d import (A1, FLAT_WORLD, SECRET, Clock, FakePlayer, FakeTransport, Pump,  # noqa: E402
                           _ready)

ROOT = Path(__file__).resolve().parent.parent
WEAPON_FILE = ROOT / "weapons" / "weaponGuiDemo3D.txt"


def _manager(tmp_path):
    weapons = tmp_path / "weapons"
    weapons.mkdir()
    (weapons / WEAPON_FILE.name).write_bytes(WEAPON_FILE.read_bytes())
    server = GameServer.__new__(GameServer)
    server.config = ServerConfig(max_players=10, serverside=True, weapons_dir=str(weapons))
    server.players = {}
    server.npc_manager = NPCManager(server)
    server.gs2_manager = GS2ScriptManager(server, str(tmp_path))
    server.gs2_manager.load()
    return server


def test_the_weapon_compiles_and_builds_the_window(tmp_path):
    server = _manager(tmp_path)
    weapon = server.gs2_manager.get_weapon("GuiDemo3D")
    assert weapon is not None and weapon.server_runtime is None     # no serverside half in the file
    assert weapon.source.lstrip().startswith("//#CLIENTSIDE")
    if not server.gs2_manager.compiler.available:
        pytest.skip("gs2test compiler binary not built")
    assert weapon.bytecode
    for word in (b"GuiWindowCtrl", b"GuiTextCtrl", b"GuiButtonCtrl", b"showtext", b"showgui", b"triggerserver",
                 b"GuiDemo3D", b"onActionClientSide"):
        assert word in weapon.bytecode, word
    # no `in` range test anywhere in the client half (gs2-dialect note, avoid on a real 5.12 client)
    assert not re.search(r"\bin\s*[|<]", weapon.clientside)


def test_the_example_world_lists_it_and_the_tools_find_the_file():
    d = load_world3d(ROOT / "config" / "world3d.json")
    assert "GuiDemo3D" in d.weapons3d and "DayNight3D" in d.weapons3d


class GuiPlayer(FakePlayer):
    """A fake TCP player with the parts the real serverside trigger path and GS1 flag writes use."""

    def __init__(self, server, *args, **kw):
        super().__init__(*args, **kw)
        self.server = server
        self.level = SimpleNamespace(get_npcs=lambda: [], _npcs={})
        self.flags = {}
        self.packets = []
        self.dispatched = []
        self._dispatch_trigger_action = self._real_dispatch      # the fake base class mocks it

    async def send_raw(self, packet):
        self.packets.append(bytes(packet))

    async def _real_dispatch(self, x, y, action, relay=False):
        self.dispatched.append((action, relay))
        return await self.server.handle_trigger_action(self, x, y, action)


async def _press(tmp_path, line, listed=("GuiDemo3D",)):
    """Log alice in over the link harness, send `line`, and return (player, 3D messages seen)."""
    server = _manager(tmp_path)
    clock = Clock()
    server.enable3d = True
    d = parse_world3d(json.dumps(dict(FLAT_WORLD, weapons3d=list(listed))))
    world = World3D(server, d, clock=clock)
    server.world3d = world
    ep = Endpoint3D(world, clock=clock, secret=SECRET)
    tr = FakeTransport()
    ep.connection_made(tr)
    alice = GuiPlayer(server, 2, "alice")
    server.players[2] = alice
    world.remember_login(alice, "pw")
    pump = Pump(clock, ep, tr)
    pump.add(A1, "alice")
    await pump.run(30, until=lambda: _ready(pump, A1))
    assert _ready(pump, A1)

    pump.clients[A1].send_text_line(line)
    got = []

    def events():
        got[:] = [Link3D.parse_text_message(e) for e in pump.events[A1] if isinstance(e, TextChannelMessage)]
        return [m for m in got if isinstance(m, textproto.EventsMsg)]

    await pump.run(5, until=events)
    return alice, got


def _tcp_actions(alice):
    from .test_level_entry_cache import split_packets
    out = []
    for packet in alice.packets:
        for packet_id, body in split_packets(packet):
            if packet_id == PLO.TRIGGERACTION:
                out.append(body[2 + 3 + 2:].decode("latin-1"))     # player id, npc id, x, y
    return out


def _trigger_lines(got):
    return [line for m in got if isinstance(m, textproto.EventsMsg) for line in m.parsed.lines]


@pytest.mark.parametrize("line", ["t weapon,GuiDemo3D,press", "t gui,GuiDemo3D,press"])
async def test_a_button_press_is_answered_on_both_paths(tmp_path, line):
    alice, got = await _press(tmp_path, line)
    assert alice.dispatched == [("serverside,GuiDemo3D,press", False)]       # no relay to level peers
    # TCP: the clientside trigger action the 2D runtime hands to the weapon's onActionClientSide.
    assert _tcp_actions(alice) == ["clientside,GuiDemo3D,server answered"]
    # 3D text channel: the server trigger line for the same weapon.
    assert _trigger_lines(got) == [textproto.ServerTriggerLine("GuiDemo3D", "weapon", "clientside",
                                                               "server answered")], got


async def test_guidemo_sets_no_flag_and_keeps_nothing_in_the_account(tmp_path):
    from pygserver.account import Account
    alice, got = await _press(tmp_path, "t weapon,GuiDemo3D,press")
    assert not [m for m in got if isinstance(m, (textproto.FlagSetMsg, textproto.FlagUnsetMsg))
                if "guidemo" in m.name]
    assert alice.flags == {}
    account = Account(account_name="alice")
    account.flags = alice.flags.copy()
    assert "guidemo" not in json.dumps(account.to_dict())


async def test_guidemo_ignores_a_3000_character_parameter(tmp_path):
    alice, got = await _press(tmp_path, "t weapon,GuiDemo3D," + "x" * 3000)
    # The text channel refuses the over-long line, so there are exactly no answers (checked as a
    # count: an `all(...)` over an empty list would pass whatever happened); if the line ever got
    # through, the one answer must be the fixed string.
    actions, lines = _tcp_actions(alice), _trigger_lines(got)
    assert len(actions) == 0 and len(lines) == 0
    assert all(a == "clientside,GuiDemo3D,server answered" for a in actions)
    assert all(l.params == "server answered" for l in lines)
    assert alice.flags == {}


async def test_the_python_half_answers_only_when_the_world_lists_the_weapon(tmp_path):
    alice, got = await _press(tmp_path, "t weapon,GuiDemo3D,press", listed=("DayNight3D",))
    assert _tcp_actions(alice) == [] and _trigger_lines(got) == []
