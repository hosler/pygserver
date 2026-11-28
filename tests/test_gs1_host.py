"""Tests for the broadened GS1 host commands/functions (setcharprop equipment
codes, setplayerprop, addweapon, triggeraction, putnpc/putnpc2, nearest-player).

These exercise the GS1Host bridge with light fakes — see test_gs1_integration
for the base wiring; this file covers the commands added on top of it.
"""
import asyncio
import time

import pytest

from pygserver.combat import CarryObjectSprite
from pygserver.gs1.host import GS1Host, _PELTWITH_TYPE, _SHOTBY_SOURCE
from pygserver.level import Level
from pygserver.npc import NPC, NPCManager
from pygserver.gs1_host import compile_gs1, run_npc_event


class FakePlayer:
    def __init__(self, pid=1):
        self.id = pid
        self.x = 10.0
        self.y = 12.0
        self.direction = 2
        self.rupees = 5
        self.hearts = 3.0
        self.account_name = "hosler"
        self.nickname = "Hos"
        self.chat = ""
        self.gani = "idle"
        self.head_image = "head0.png"
        self.body_image = "body.png"
        self.sword_image = ""
        self.shield_image = ""
        self.colors = [0, 0, 0, 0, 0]
        self.weapons = []
        self.flags = {}
        self.sent = []

    def add_weapon(self, name):
        if name not in self.weapons:
            self.weapons.append(name)

    def has_weapon(self, name):
        return name in self.weapons

    async def send_raw(self, packet):
        self.sent.append(packet)

    def mark_dirty(self):
        pass


class FakeLevel:
    name = "testlevel"

    def __init__(self):
        self._npcs = []
        self._player_ids = set()

    def add_npc(self, npc):
        npc.level = self
        self._npcs.append(npc)

    def remove_npc(self, npc):
        npc.level = None

    def get_player_ids(self):
        return self._player_ids

    def get_npcs(self):
        return list(self._npcs)


def make_npc(code, level=None):
    npc = NPC(1, "t")
    npc.level = level or FakeLevel()
    npc.gs1_program = compile_gs1(code)
    npc.gs1_source = code
    return npc


_PREDICATE_CASES = [
    "playeronline", "isweapon", "playerswimming", "carrying",
    "carriesbush", "carriesstone", "carriesvase", "carriessign",
    "carriesblackstone", "carriesnpc", "weaponsenabled", "playeronhorse",
    "playerismale", "playerisfemale", "isleader", "visible",
    "shotbyplayer", "shotbybaddy", "shotbynpc",
    *_PELTWITH_TYPE,
    "isonmap", "compsdead",
]


@pytest.mark.parametrize("name", _PREDICATE_CASES)
def test_predicate_builtins_are_bools_and_work_in_bare_conditions(
        monkeypatch, name):
    player = FakePlayer()
    player.carrysprite = 0
    player.carryNPC = 0
    player.weapons_disabled = False
    player.gender = 0

    class HorseManager:
        @staticmethod
        def is_mounted(pid):
            return True

    class Server:
        horse_manager = HorseManager()

    server = Server()
    event = "created"
    source = None
    carryobject_type = None
    expected = name != "isweapon"

    monkeypatch.setattr(GS1Host, "_player_is_swimming",
                        lambda host, acting_player: True)
    monkeypatch.setattr(GS1Host, "_leader_player",
                        lambda host, ctx: ctx.player)
    monkeypatch.setattr(GS1Host, "_gmap_info",
                        lambda host, ctx: object())
    monkeypatch.setattr(GS1Host, "_all_baddies_dead",
                        lambda host, ctx: True)

    carry_sprites = {
        "carriesbush": CarryObjectSprite.BUSH,
        "carriesstone": CarryObjectSprite.STONE,
        "carriesvase": CarryObjectSprite.VASE,
        "carriessign": CarryObjectSprite.SIGN,
        "carriesblackstone": CarryObjectSprite.BLACKSTONE,
    }
    if name == "carrying":
        player.carrysprite = CarryObjectSprite.BUSH
    elif name in carry_sprites:
        player.carrysprite = carry_sprites[name]
    elif name == "carriesnpc":
        player.carryNPC = 7
    elif name == "playerisfemale":
        player.gender = 1
    elif name in _SHOTBY_SOURCE:
        event = "wasshot"
        source = _SHOTBY_SOURCE[name]
    elif name in _PELTWITH_TYPE:
        event = "waspelt"
        carryobject_type = _PELTWITH_TYPE[name]

    npc = make_npc(
        f"if ({event}) {{ if ({name}) {{ this.hit=true; }}"
        " else { this.hit=false; } }"
    )
    run_npc_event(
        npc, event, server, player, source=source,
        carryobject_type=carryobject_type,
    )
    value = npc._gs1_ctx.host.get_builtin(name, [], npc._gs1_ctx)
    assert type(value) is bool
    assert npc.gs1_scopes["this"]["hit"] is expected


def test_bare_save_aliases_this_save_in_same_event():
    npc = make_npc(
        "if (created) { save[0]=1; this.first=save[0];"
        " this.save[1]=2; this.second=save[1]; }"
    )

    run_npc_event(npc, "created", None, None)

    assert npc.gs1_scopes["this"]["save"][:2] == [1.0, 2.0]
    assert npc.gs1_scopes["this"]["first"] == 1.0
    assert npc.gs1_scopes["this"]["second"] == 2.0


def test_paramscount_counts_the_action_params():
    # GS1Variables.cpp:449-455 (origin/beta4): max(1, event.args.size()) - 1,
    # where event arg 0 is the action name.
    npc = make_npc(
        "if (actionping) { this.n=paramscount; }")

    run_npc_event(npc, "actionping", None, None, params=["a", "b", "c"])
    assert npc.gs1_scopes["this"]["n"] == 3.0

    run_npc_event(npc, "actionping", None, None)
    assert npc.gs1_scopes["this"]["n"] == 0.0


def test_copystrings_copies_prefixed_variables_and_hidesword_is_ignored():
    # fn_copystrings (GS1Commands.cpp:1076-1103): bare names are client
    # storage; this./level. drop the scope word.
    player = FakePlayer()
    npc = make_npc(
        "if (created) { hidesword; flagone=1; flagtwo=2; other=3;"
        " this.src_a=7; this.src_b=9;"
        " copystrings flag,copy_; copystrings this.src_,this.dst_; }")

    run_npc_event(npc, "created", None, player)

    assert player.flags["copy_one"] == 1.0
    assert player.flags["copy_two"] == 2.0
    assert "copy_other" not in player.flags
    assert player.flags["flagone"] == 1.0
    this = npc.gs1_scopes["this"]
    assert this["dst_a"] == 7.0 and this["dst_b"] == 9.0
    assert this["src_a"] == 7.0


def test_playerscount_is_current_level_population():
    level = FakeLevel()
    level._player_ids.update({1, 2})
    players = {1: FakePlayer(1), 2: FakePlayer(2)}

    class Server:
        @staticmethod
        def get_player(pid):
            return players.get(pid)

    npc = make_npc(
        "if (created) { if (playerscount==2) { this.ready=true; } }",
        level,
    )

    run_npc_event(npc, "created", Server(), players[1])

    assert npc.gs1_scopes["this"]["ready"] is True


def test_with_getplayer_writes_the_live_player():
    level = FakeLevel()
    level._player_ids.add(1)
    player = FakePlayer(1)

    class Server:
        @staticmethod
        def get_player(pid):
            return player if pid == 1 else None

    npc = make_npc(
        "if (created) { with (getplayer(hosler)) { x=25; hearts=4; } }",
        level,
    )
    run_npc_event(npc, "created", Server(), player)
    assert (player.x, player.hearts) == (25.0, 4.0)


def test_with_missing_object_skips_the_block():
    npc = make_npc(
        "if (created) { with (getnpc(missing)) { x=17; } }")
    run_npc_event(npc, "created", None, None)
    assert npc.x != 17.0


def test_with_getplayer_bare_flag_falls_through_and_timeout_stays_npc_owned():
    level = FakeLevel()
    level._player_ids.add(1)
    player = FakePlayer(1)

    class Server:
        @staticmethod
        def get_player(pid):
            return player if pid == 1 else None

    npc = make_npc(
        "if (created) { set myflag; with (getplayer(hosler)) {"
        " if (myflag) { this.inside = 1; } timeout = .5; } }",
        level,
    )
    run_npc_event(npc, "created", Server(), player)

    assert npc.gs1_scopes["this"]["inside"] == 1.0
    assert npc._timer_end > 0
    assert not hasattr(player, "timeout")


def test_with_getplayer_flushes_non_acting_player_props():
    level = FakeLevel()
    level._player_ids.update((1, 2))
    acting, other = FakePlayer(1), FakePlayer(2)
    other.account_name = "bob"

    class Server:
        @staticmethod
        def get_player(pid):
            return {1: acting, 2: other}.get(pid)

    npc = make_npc(
        "if (created) { with (getplayer(bob)) { hearts = 1; } }", level)
    run_npc_event(npc, "created", Server(), acting)

    assert other.hearts == 1.0
    assert other._gs1_dirty_props == {}


def test_makevar_accepts_runtime_namespace_aliases():
    player = FakePlayer()
    npc = make_npc(
        'if (created) { clientr.answer = 7; serverr.answer = 9;'
        ' this.a = makevar("clientr.answer");'
        ' this.b = makevar("serverr.answer"); }')
    run_npc_event(npc, "created", object(), player)

    assert npc.gs1_scopes["this"]["a"] == 7.0
    assert npc.gs1_scopes["this"]["b"] == 9.0


def test_savelog2_emits_a_server_log_record(caplog):
    npc = make_npc('if (created) { savelog2 "audit","hello"; }')
    with caplog.at_level("INFO", logger="pygserver.gs1.script"):
        run_npc_event(npc, "created", None, None)
    assert any("hello" in record.getMessage() for record in caplog.records)


# -- setcharprop (NPC appearance) ------------------------------------------
def test_setcharprop_equipment_codes():
    npc = make_npc(
        "if (created) {"
        " setcharprop #1,sword3.png; setcharprop #2,shield2.png;"
        " setcharprop #3,head5.png; setcharprop #8,body2.png;"
        " setcharprop #7,walk; setcharprop #n,Guard; setcharprop #c,Halt!; }")
    run_npc_event(npc, "created", None, None)
    assert npc.sword_image == "sword3.png"
    assert npc.shield_image == "shield2.png"
    assert npc.head_image == "head5.png"
    assert npc.body_image == "body2.png"
    assert npc.gani == "walk"
    assert npc.nickname == "Guard"
    assert npc.message == "Halt!"
    assert npc._dirty is True


def test_setcharprop_colors():
    # #C0-#C7 take classic colour NAMES, not raw indices (matches the C++
    # engine, verified by game_tester --gs1): "red" -> 4, "green" -> 7, and a
    # value that isn't a colour name resolves to 0.
    npc = make_npc("if (created) { setcharprop #C0,red; setcharprop #C4,green;"
                   " setcharprop #C1,9; }")
    run_npc_event(npc, "created", None, None)
    assert npc.colors[0] == 4   # red
    assert npc.colors[4] == 7   # green
    assert npc.colors[1] == 0   # "9" is not a colour name -> 0


# -- #C0-#C7 READ side (GS1MessageCodes.cpp mc_CharacterProperty +
#    mc_C: the value of a #C code is the classic colour NAME of the slot) ----
def test_color_read_bare_copy_idiom_is_npc_self_roundtrip():
    # the real-corpus idiom `setcharprop #C0,#C0`: setcharprop pushes the NPC
    # as the current source BEFORE its value args are evaluated
    # (processBuiltInCommand, GS1Commands.cpp:430), so bare #C0 reads the
    # NPC's OWN slot as its colour name and the write round-trips — it must
    # NOT read the player's slot, and must not zero the slot ("" -> 0/white
    # was the old bug). Verified live vs gs2emu (game_tester --gs1).
    npc = make_npc("if (playertouchsme) { setplayerprop #C0,green;"
                   " setcharprop #C0,brown; setcharprop #C0,#C0; }")
    p = FakePlayer()
    run_npc_event(npc, "playertouchsme", None, p)
    assert p.colors[0] == 7       # green written to the player
    assert npc.colors[0] == 12    # brown preserved (not 7, not 0)


def test_color_read_bare_in_setplayerprop_reads_player():
    # symmetric push: setplayerprop pushes the acting player, so bare #C1 in
    # its value arg reads the PLAYER's slot
    npc = make_npc("if (playertouchsme) {"
                   " setplayerprop #C1,darkred; setplayerprop #C3,#C1; }")
    p = FakePlayer()
    run_npc_event(npc, "playertouchsme", None, p)
    assert p.colors[1] == 5
    assert p.colors[3] == 5


def test_color_read_bare_outside_charprop_reads_initiating_player():
    # outside setcharprop/setplayerprop the source stack is empty, so bare
    # #C0 resolves to the initiating player (getCurrentSource(true))
    npc = make_npc("if (playertouchsme) { message #C0; }")
    p = FakePlayer()
    p.colors = [13, 0, 0, 0, 0]
    run_npc_event(npc, "playertouchsme", None, p)
    assert npc.message == "cynober"


def test_color_read_bare_falls_back_to_npc_without_player():
    # no acting player -> the NPC itself (both via the setcharprop push and
    # the original-source fallback)
    npc = make_npc("if (created) { setcharprop #C2,blue; setcharprop #c,#C2; }")
    run_npc_event(npc, "created", None, None)
    assert npc.colors[2] == 10
    assert npc.message == "blue"


def test_color_read_index_minus1_is_source_npc():
    npc = make_npc("if (playertouchsme) {"
                   " setcharprop #C0,pink; setcharprop #c,#C0(-1); }")
    p = FakePlayer()
    p.colors = [4, 0, 0, 0, 0]   # player slot 0 is red; must NOT be read
    run_npc_event(npc, "playertouchsme", None, p)
    assert npc.message == "pink"


def test_color_read_index_zero_is_acting_player():
    npc = make_npc("if (playertouchsme) {"
                   " setplayerprop #C1,red; setcharprop #c,#C1(0); }")
    p = FakePlayer()
    run_npc_event(npc, "playertouchsme", None, p)
    assert npc.message == "red"


def test_color_read_out_of_enum_value_is_empty():
    # getColorNameFromId (Character.h:717-725, 37fff839): 20+ are the HTML
    # colours, past those "". (Bare #C0 inside setcharprop reads the NPC's
    # own slot, so poison that.)
    npc = make_npc("if (playertouchsme) { setcharprop #c,X#C0Y; }")
    npc.colors[0] = 25           # HTML colour 5: beige
    p = FakePlayer()
    run_npc_event(npc, "playertouchsme", None, p)
    assert npc.message == "XbeigeY"
    npc.colors[0] = 170          # past the 150 HTML colours
    run_npc_event(npc, "playertouchsme", None, p)
    assert npc.message == "XY"


def test_color_write_takes_html_names_case_insensitively():
    # getColorIdFromName (Character.h:727-735): classic first, then HTML + 20.
    npc = make_npc("if (playertouchsme) { setcharprop #C0,AliceBlue;"
                   " setcharprop #C1,GREEN; setcharprop #C2,nosuch; }")
    p = FakePlayer()
    run_npc_event(npc, "playertouchsme", None, p)
    assert npc.colors[:3] == [20, 7, 0]


# -- hurt (argument is HALF-hearts: GS1Commands.cpp fn_hurt) -----------------
def test_hurt_subtracts_halfhearts():
    npc = make_npc("if (playertouchsme) { hurt 1; }")
    p = FakePlayer()
    p.hearts = 3.0
    run_npc_event(npc, "playertouchsme", None, p)
    assert p.hearts == 2.5


def test_hurt_floors_argument():
    # DoubleAsIntegralFloor: hurt 1.9 == hurt 1 == half a heart
    npc = make_npc("if (playertouchsme) { hurt 1.9; }")
    p = FakePlayer()
    p.hearts = 3.0
    run_npc_event(npc, "playertouchsme", None, p)
    assert p.hearts == 2.5


def test_hurt_clamps_at_zero_instead_of_going_negative():
    # A `hurt` for more halfhearts than the player has left must not drive
    # hearts negative (previously `hurt 20` on 3 hearts left player.hearts
    # at -7.0). No server/combat_manager here, so death-handling is simply
    # skipped, but the clamp itself must not depend on it.
    npc = make_npc("if (playertouchsme) { hurt 20; }")
    p = FakePlayer()
    p.hearts = 3.0
    run_npc_event(npc, "playertouchsme", None, p)
    assert p.hearts == 0.0


def test_hurt_clamps_and_triggers_death():
    from pygserver.combat import DamageType
    from pygserver.protocol.constants import PLPROP

    async def main():
        sent = []

        class RichPlayer(FakePlayer):
            async def send_props(self, props):
                sent.append(props)

        cm = _FakeCombatMgr()

        class Server:
            combat_manager = cm

        npc = make_npc("if (playertouchsme) { hurt 20; }")
        p = RichPlayer()
        p.hearts = 3.0
        run_npc_event(npc, "playertouchsme", Server(), p)
        await asyncio.sleep(0)  # let the scheduled send_props/death run

        assert p.hearts == 0.0
        merged = {}
        for d in sent:
            merged.update(d)
        assert merged[PLPROP.CURPOWER] == 0  # never negative
        assert cm.died == [(p.id, None, DamageType.OTHER)]

    asyncio.run(main())


def test_setcharprop_gani_attributes():
    from pygserver.protocol.constants import NPCPROP

    npc = make_npc(
        "if (created) { setcharprop #P1,sword; setcharprop #P10,bow;"
        " setcharprop #P30,last; }")
    run_npc_event(npc, "created", None, None)
    assert npc.gattribs[NPCPROP.GATTRIB1] == "sword"
    assert npc.gattribs[NPCPROP.GATTRIB10] == "bow"
    assert npc.gattribs[NPCPROP.GATTRIB30] == "last"
    assert npc._dirty is True
    assert isinstance(npc.build_props_packet(), bytes)  # gani attrs serialize ok


def test_setplayerprop_gani_attributes():
    from pygserver.protocol.constants import PLPROP

    async def main():
        sent = []

        class RichPlayer(FakePlayer):
            async def send_props(self, props):
                sent.append(props)

        npc = make_npc(
            "if (playertouchsme) { setplayerprop #P1,walk; setplayerprop #P10,run; }")
        p = RichPlayer()
        run_npc_event(npc, "playertouchsme", None, p)
        await asyncio.sleep(0)
        assert p.gattribs[PLPROP.GATTRIB1] == "walk"
        assert p.gattribs[PLPROP.GATTRIB10] == "run"
        merged = {}
        for d in sent:
            merged.update(d)
        assert merged[PLPROP.GATTRIB1] == "walk"
        assert merged[PLPROP.GATTRIB10] == "run"

    asyncio.run(main())


# -- setplayerprop (player appearance, propagated to client) ---------------
def test_setplayerprop_codes_and_propagation():
    from pygserver.protocol.constants import PLPROP

    async def main():
        sent = []

        class RichPlayer(FakePlayer):
            async def send_props(self, props):
                sent.append(props)

        npc = make_npc(
            "if (playertouchsme) {"
            " setplayerprop #n,NewNick; setplayerprop #c,hi there;"
            " setplayerprop #7,dance; setplayerprop #C1,red; }")  # red = index 4
        p = RichPlayer()
        run_npc_event(npc, "playertouchsme", None, p)
        await asyncio.sleep(0)  # let the scheduled send_props run
        assert p.nickname == "NewNick"
        assert p.chat == "hi there"
        assert p.gani == "dance"
        assert p.colors[1] == 4
        merged = {}
        for d in sent:
            merged.update(d)
        assert merged[PLPROP.NICKNAME] == "NewNick"
        assert merged[PLPROP.CURCHAT] == "hi there"
        assert merged[PLPROP.GANI] == "dance"
        assert merged[PLPROP.COLORS] == [0, 4, 0, 0, 0]

    asyncio.run(main())


# -- addweapon -------------------------------------------------------------
def test_addweapon_adds_and_sends_packet():
    from pygserver.gs2 import GS2Script

    class GS2:
        def get_weapon(self, name):
            return (GS2Script(kind="weapon", name="bow", image="bow.png",
                              clientside="//bow")
                    if name == "bow" else None)

    class Server:
        gs2_manager = GS2()

    async def main():
        npc = make_npc("if (playertouchsme) { addweapon bow; }")
        p = FakePlayer()
        run_npc_event(npc, "playertouchsme", Server(), p)
        await asyncio.sleep(0)  # let the scheduled send_raw run
        assert "bow" in p.weapons
        assert len(p.sent) == 1  # weapon packet pushed to client

    asyncio.run(main())


def test_toweapons_stores_and_serves_the_npc_image_and_script(tmp_path):
    from pygserver.gs2 import GS2ScriptManager

    class Config:
        weapons_dir = str(tmp_path / "weapons")

    class Server:
        config = Config()

    async def main():
        server = Server()
        server.gs2_manager = GS2ScriptManager(server, str(tmp_path))
        source = (
            "if (created) { setimg wand.png; } "
            "if (playertouchsme) { toweapons magicwand; } "
            "//#CLIENTSIDE\nif (weaponfired) { setani cast; }"
        )
        npc = make_npc(source)
        player = FakePlayer()

        run_npc_event(npc, "created", server, None)
        run_npc_event(npc, "playertouchsme", server, player)
        await asyncio.sleep(0)

        weapon = server.gs2_manager.get_weapon("magicwand")
        assert weapon is not None
        assert weapon.image == "wand.png"
        assert weapon.source == source
        assert weapon.clientside == "if (weaponfired) { setani cast; }"
        assert "magicwand" in player.weapons
        assert len(player.sent) == 1
        assert b"wand.png" in player.sent[0]
        assert b"if (weaponfired) { setani cast; }" in player.sent[0]

        saved = (tmp_path / "weapons" / "weaponmagicwand.txt").read_text(
            encoding="latin-1")
        assert source in saved

    asyncio.run(main())


def test_toweapons_markerless_script_sends_the_whole_script(tmp_path):
    from pygserver.gs2 import GS2ScriptManager

    class Config:
        weapons_dir = str(tmp_path / "weapons")

    class Server:
        config = Config()

    async def main():
        server = Server()
        server.gs2_manager = GS2ScriptManager(server, str(tmp_path))
        source = (
            "if (playertouchsme) { toweapons magicwand; } "
            "if (weaponfired) { setani cast; }"
        )
        npc = make_npc(source)
        player = FakePlayer()

        run_npc_event(npc, "playertouchsme", server, player)
        await asyncio.sleep(0)

        weapon = server.gs2_manager.get_weapon("magicwand")
        assert weapon.clientside == source
        assert source.encode("latin-1") in player.sent[0]

    asyncio.run(main())


def test_hasweapon_function():
    npc = make_npc("if (playertouchsme) { if (hasweapon(bow)) { message armed; } }")
    p = FakePlayer()
    p.weapons = ["bow"]
    run_npc_event(npc, "playertouchsme", None, p)
    assert npc.message == "armed"


# -- triggeraction ---------------------------------------------------------
def test_triggeraction_dispatches_to_server():
    calls = []

    class Server:
        async def handle_trigger_action(self, player, x, y, action, from_script=False):
            assert from_script is True
            calls.append((player, x, y, action))

    async def main():
        npc = make_npc("if (playertouchsme) { triggeraction 30,31,warp,cave.nw,5,6; }")
        p = FakePlayer()
        run_npc_event(npc, "playertouchsme", Server(), p)
        await asyncio.sleep(0)
        assert len(calls) == 1
        _, x, y, action = calls[0]
        assert (x, y) == (30.0, 31.0)
        # token[0] is a synthetic prefix; handle_trigger_action reads token[1]
        assert action == "gs1,warp,cave.nw,5,6"

    asyncio.run(main())


# -- putnpc / putnpc2 ------------------------------------------------------
class SpawnServer:
    def __init__(self):
        self.npc_manager = NPCManager(self)
        self.broadcasts = []

    async def broadcast_to_level(self, name, packet, *a, **k):
        self.broadcasts.append((name, packet))


def test_putnpc_creates_level_npc():
    async def main():
        server = SpawnServer()
        level = FakeLevel()
        npc = make_npc("if (playertouchsme) { putnpc guard.png,,40,41; }", level)
        p = FakePlayer()
        run_npc_event(npc, "playertouchsme", server, p)
        await asyncio.sleep(0)
        spawned = [n for n in server.npc_manager._npcs.values() if n.image == "guard.png"]
        assert len(spawned) == 1
        assert (spawned[0].x, spawned[0].y) == (40.0, 41.0)
        assert spawned[0].level is level

    asyncio.run(main())


def test_putnpc2_attaches_inline_script():
    async def main():
        server = SpawnServer()
        level = FakeLevel()
        # putnpc2 takes a braced script block; a bare command runs on every
        # event, so attach_gs1 firing 'created' executes the setimg.
        npc = make_npc(
            "if (playertouchsme) { putnpc2 12,13,{ setimg born.png; }; }", level)
        p = FakePlayer()
        run_npc_event(npc, "playertouchsme", server, p)
        await asyncio.sleep(0)
        spawned = [n for n in server.npc_manager._npcs.values() if n.image == "born.png"]
        assert len(spawned) == 1  # inline script ran

    asyncio.run(main())


# -- nearest-player functions ----------------------------------------------
class NearestServer:
    def __init__(self, players):
        self._players = {p.id: p for p in players}

    def get_player(self, pid):
        return self._players.get(pid)


def _level_with_players(*players):
    level = FakeLevel()
    for p in players:
        p.level = level
        level._player_ids.add(p.id)
    return level


def test_getnearestplayer_sets_context_player():
    far = FakePlayer(pid=1)
    far.x, far.y = 50.0, 50.0
    near = FakePlayer(pid=2)
    near.x, near.y = 11.0, 11.0
    level = _level_with_players(far, near)
    server = NearestServer([far, near])
    npc = make_npc(
        "if (timeout) { if (getnearestplayer(10,10) > 0) { message saw #n; } }", level)
    run_npc_event(npc, "timeout", server, None)
    # nearest is pid 2; ctx.player got set so #n resolves to that player
    assert npc.message == "saw Hos"


def test_findnearestplayer_returns_flag():
    near = FakePlayer(pid=2)
    near.x, near.y = 11.0, 11.0
    level = _level_with_players(near)
    server = NearestServer([near])
    npc = make_npc(
        "if (timeout) { this.found = findnearestplayer(10,10); }", level)
    run_npc_event(npc, "timeout", server, None)
    assert npc.gs1_scopes["this"]["found"] == 1.0


def test_getnearestplayers_returns_sorted_ids():
    a = FakePlayer(pid=1)
    a.x, a.y = 30.0, 30.0
    b = FakePlayer(pid=2)
    b.x, b.y = 11.0, 11.0
    level = _level_with_players(a, b)
    server = NearestServer([a, b])
    npc = make_npc(
        "if (timeout) { temp.ids = getnearestplayers(10,10); "
        "this.n = arraylen(temp.ids); }", level)
    run_npc_event(npc, "timeout", server, None)
    assert npc.gs1_scopes["this"]["n"] == 2.0


# -- color setters + destroy -----------------------------------------------
def test_color_setters_set_player_slots():
    from pygserver.protocol.constants import PLPROP

    async def main():
        sent = []

        class RichPlayer(FakePlayer):
            async def send_props(self, props):
                sent.append(props)

        npc = make_npc(
            "if (playertouchsme) { setskincolor 1; setcoatcolor 2; setsleevecolor 3;"
            " setshoecolor 4; setbeltcolor 5; }")
        p = RichPlayer()
        run_npc_event(npc, "playertouchsme", None, p)
        await asyncio.sleep(0)
        assert p.colors == [1, 2, 3, 4, 5]
        merged = {}
        for d in sent:
            merged.update(d)
        assert merged[PLPROP.COLORS] == [1, 2, 3, 4, 5]

    asyncio.run(main())


def test_appearance_setters():
    from pygserver.protocol.constants import PLPROP

    async def main():
        sent = []

        class RichPlayer(FakePlayer):
            async def send_props(self, props):
                sent.append(props)

        npc = make_npc(
            "if (playertouchsme) { sethead head9.png; setbody body3.png;"
            " setsword blade.png,4; setshield guard.png,2; }")
        p = RichPlayer()
        run_npc_event(npc, "playertouchsme", None, p)
        await asyncio.sleep(0)
        assert p.head_image == "head9.png"
        assert p.body_image == "body3.png"
        assert (p.sword_image, p.sword_power) == ("blade.png", 4)
        assert (p.shield_image, p.shield_power) == ("guard.png", 2)
        merged = {}
        for d in sent:
            merged.update(d)
        assert merged[PLPROP.HEADIMAGE] == "head9.png"
        assert merged[PLPROP.SWORDPOWER] == (4, "blade.png")

    asyncio.run(main())


def test_destroy_removes_npc():
    async def main():
        server = SpawnServer()
        level = FakeLevel()
        npc = server.npc_manager.create_npc(level=level, x=5.0, y=5.0)
        server.npc_manager.attach_gs1(npc, "if (playertouchsme) { destroy; }")
        assert npc.id in server.npc_manager._npcs
        p = FakePlayer()
        p.level = level
        from pygserver.gs1_host import run_npc_event as rne
        rne(npc, "playertouchsme", server, p)
        await asyncio.sleep(0)
        assert npc.id not in server.npc_manager._npcs

    asyncio.run(main())


# -- items / board / state / carry / combat --------------------------------
class _FakeItemMgr:
    def __init__(self):
        self.spawned = []
        self.removed = []
        self._items = []

    async def spawn_item(self, level, x, y, item_type):
        self.spawned.append((level.name, x, y, item_type))

    def get_items_on_level(self, name):
        return list(self._items)

    async def remove_item(self, name, x, y):
        self.removed.append((name, x, y))


class _FakeCombatMgr:
    def __init__(self):
        self.damaged = []
        self.died = []

    async def apply_damage(self, player, dmg, kx, ky, dtype=None, attacker=None):
        self.damaged.append((player.id, dmg, kx, ky))

    async def handle_player_death(self, player, killer_id=None, damage_type=None):
        self.died.append((player.id, killer_id, damage_type))


def test_lay_spawns_item():
    from pygserver.protocol.constants import LevelItemType

    async def main():
        class Server:
            item_manager = _FakeItemMgr()
            async def broadcast_to_level(self, *a, **k): pass
        server = Server()
        level = FakeLevel()
        npc = make_npc("if (created) { lay 5; }", level)  # 5 = HEART
        npc.x, npc.y = 12.0, 13.0
        run_npc_event(npc, "created", server, None)
        await asyncio.sleep(0)
        assert server.item_manager.spawned == [("testlevel", 12.0, 13.0, LevelItemType(5))]

    asyncio.run(main())


def test_take_removes_nearby_items():
    from pygserver.protocol.constants import LevelItemType
    from types import SimpleNamespace

    async def main():
        im = _FakeItemMgr()
        im._items = [SimpleNamespace(x=11.0, y=11.0, item_type=LevelItemType(5)),
                     SimpleNamespace(x=40.0, y=40.0, item_type=LevelItemType(5))]

        class Server:
            item_manager = im
            async def broadcast_to_level(self, *a, **k): pass
        npc = make_npc("if (created) { take 5; }", FakeLevel())
        npc.x, npc.y = 10.0, 10.0
        run_npc_event(npc, "created", Server(), None)
        await asyncio.sleep(0)
        assert im.removed == [("testlevel", 11.0, 11.0)]  # only the nearby one

    asyncio.run(main())


def test_setplayerdir():
    npc = make_npc("if (playertouchsme) { setplayerdir 3; }")
    p = FakePlayer()
    run_npc_event(npc, "playertouchsme", None, p)
    assert p.direction == 3


def test_carry_and_blockflags():
    npc = make_npc("if (created) { carryobject; canbecarried; canbepushed; }")
    run_npc_event(npc, "created", None, None)
    assert npc.gani == "carrystill"
    assert npc.block_flags == 0x02 | 0x08
    # throwcarry resets a carry gani
    npc2 = make_npc("if (created) { throwcarry; }")
    npc2.gani = "carrypeople"
    run_npc_event(npc2, "created", None, None)
    assert npc2.gani == "idle"


def test_updateboard_broadcasts_region():
    async def main():
        sent = []

        class Server:
            async def broadcast_to_level(self, name, packet, *a, **k):
                sent.append(packet)
        level = Level("test.nw")
        npc = make_npc("if (created) { tiles[1,2] = 77; updateboard 0,0,4,4; }", level)
        run_npc_event(npc, "created", Server(), None)
        await asyncio.sleep(0)
        assert len(sent) == 1 and isinstance(sent[0], bytes)
        # {GCHAR x y w h} then 16 GSHORT tiles, the written one in row 2, column 1.
        packet = sent[0]
        assert [packet[1 + i] - 32 for i in range(4)] == [0, 0, 4, 4]
        encoded = packet[5:5 + 32]
        tiles = [((encoded[i] - 32) << 7) + encoded[i + 1] - 32
                 for i in range(0, 32, 2)]
        assert tiles[2 * 4 + 1] == 77

    asyncio.run(main())


def test_putexplosion_leaves_player_damage_to_clients():
    async def main():
        cm = _FakeCombatMgr()
        from unittest.mock import AsyncMock
        cm.blast_level_objects = AsyncMock()
        near = FakePlayer(pid=1)
        near.x, near.y = 30.0, 30.0
        far = FakePlayer(pid=2)
        far.x, far.y = 50.0, 50.0
        level = _level_with_players(near, far)

        class Server:
            combat_manager = cm
            def get_player(self, pid):
                return {1: near, 2: far}.get(pid)
            async def broadcast_to_level(self, *a, **k): pass
        npc = make_npc("if (created) { putexplosion 3,30,30; }", level)
        run_npc_event(npc, "created", Server(), None)
        await asyncio.sleep(0)
        # FourPlay TExplosion.cpp:48-96: the victim client owns damage.
        assert cm.damaged == []
        cm.blast_level_objects.assert_awaited_once_with(
            level, 30, 30, 3, 1, script=True, admitted=True)

    asyncio.run(main())


def test_sendtorc_uses_shared_rc_chat_processor():
    async def main():
        class RC:
            def __init__(self):
                self.messages = []

            async def process_chat(self, message, session=None):
                self.messages.append((message, session))

        rc = RC()

        class Server:
            rc_manager = rc

        npc = make_npc('if (created) { sendtorc "hello staff"; sendtorc /version; }')
        run_npc_event(npc, "created", Server(), None)
        await asyncio.sleep(0)
        assert rc.messages == [('\"hello staff\"', None), ("/version", None)]

    asyncio.run(main())


def test_hitplayer_uses_halfhearts_and_cpp_push_encoding():
    async def main():
        target = FakePlayer()
        target.x, target.y = 10.0, 10.0
        level = _level_with_players(target)
        cm = _FakeCombatMgr()

        class Server:
            combat_manager = cm

            def get_player(self, pid):
                return target if pid == target.id else None

        npc = make_npc("if (created) { hitplayer 0,3.9,9,10; }", level)
        run_npc_event(npc, "created", Server(), None)
        await asyncio.sleep(0)
        # (player centre = top-left + (1.5, 2.0)) - from = (2.5, 2.0), normalized,
        # push 4 tiles, *16, midpoint 64 (12ad27cf; was (128, 64) from top-left)
        assert cm.damaged == [(target.id, 3, 113, 103)]

    asyncio.run(main())


def test_hitnpc_uses_halfhearts_and_normalized_push_direction():
    async def main():
        level = FakeLevel()
        source = make_npc("if (created) { hitnpc 1,3.9,5,8; }", level)
        target = NPC(2, "target")
        target.x, target.y, target.hearts = 8.0, 12.0, 3.0
        level._npcs = [source, target]

        class Manager:
            async def on_npc_washit(self, *args):
                pass

        class Server:
            npc_manager = Manager()

        run_npc_event(source, "created", Server(), None)
        await asyncio.sleep(0)
        assert target.hearts == 1.5
        assert target.hurt_dxdy == (19, 25)

    asyncio.run(main())


# -- horse commands --------------------------------------------------------
class HorseServer:
    def __init__(self):
        from pygserver.horse import HorseManager
        self.horse_manager = HorseManager(self)

    async def broadcast_to_level(self, *a, **k):
        pass


def test_puthorse_adds_horse_to_level():
    async def main():
        server = HorseServer()
        level = FakeLevel()
        npc = make_npc("if (created) { puthorse ride.png,33,34; }", level)
        run_npc_event(npc, "created", server, None)
        await asyncio.sleep(0)
        horses = server.horse_manager.get_horses_on_level(level.name)
        assert len(horses) == 1
        assert horses[0].image == "ride.png"
        assert (horses[0].x, horses[0].y) == (33.0, 34.0)

    asyncio.run(main())


def test_takehorse_mounts_npc_and_removes_horse():
    async def main():
        server = HorseServer()
        level = FakeLevel()
        await server.horse_manager.add_horse(level, 10.0, 10.0, image="brown.png")
        npc = make_npc("if (created) { takehorse 0; }", level)
        run_npc_event(npc, "created", server, None)
        await asyncio.sleep(0)
        assert npc.horse_image == "brown.png"
        assert server.horse_manager.get_horses_on_level(level.name) == []

    asyncio.run(main())


# -- server-owned showimg / clock / freeze / glove semantics ---------------
def test_showimg_initial_packet_is_minimal_and_stateful():
    async def main():
        server = SpawnServer()
        npc = make_npc(
            "if (created) { showimg 1,pic.png,3,4; changeimgzoom 1,1.5; }"
        )
        run_npc_event(npc, "created", server, None)
        await asyncio.sleep(0)
        assert npc.showimgs == {
            1: {0: "pic.png", 1: 6, 2: 8, 6: 15}
        }
        initial = server.broadcasts[0][1]
        assert initial == bytes([
            198, 32, 32, 33, 43,       # packet 166, NPC 1, image index 1
            32, 39,                    # prop 0, string length 7
            *b"pic.png",
            33, 38, 34, 40,           # x=6, y=8
            10,
        ])
        # The change packet contains only selector + changed zoom property.
        assert server.broadcasts[1][1] == bytes(
            [198, 32, 32, 33, 43, 38, 47, 10]
        )

    asyncio.run(main())


def test_hideimgs_resets_and_replays_remaining_layers_and_ignores_local_range():
    async def main():
        server = SpawnServer()
        npc = make_npc(
            "if (created) { showimg 1,a.png,1,2; showimg 2,b.png,3,4;"
            " showimg 200,local.png,5,6; hideimgs 1,1; }"
        )
        run_npc_event(npc, "created", server, None)
        await asyncio.sleep(0)
        assert set(npc.showimgs) == {2}
        assert len(server.broadcasts) == 3  # index 200 never broadcasts
        hide = server.broadcasts[-1][1]
        assert hide[4] == 41               # selector 9: clear all
        assert hide[5] == 44               # then replay index 2

    asyncio.run(main())


@pytest.mark.parametrize(
    ("command", "remaining"),
    [
        ("hideimgs;", set()),
        ("hideimgs 2;", {1}),
        ("hideimgs 2,3;", {1, 4}),
    ],
)
def test_hideimgs_all_open_ended_and_inclusive_forms(command, remaining):
    npc = make_npc(
        "if (created) {"
        " showimg 1,a.png,1,1; showimg 2,b.png,1,1;"
        " showimg 3,c.png,1,1; showimg 4,d.png,1,1;"
        f" {command} }}"
    )
    run_npc_event(npc, "created", None, None)
    assert set(npc.showimgs) == remaining


@pytest.mark.parametrize("args,expected", [
    ("1,32,17", (32, 17)), ("1,0,0", (0, 0)), ("1,17,17", (17, 17)),
    ("1,16.9,3.2", (16, 3)), ("2,40,40", None)])
def test_setshape_stores_exact_pixels(args, expected):
    npc = make_npc("if (created) { setshape " + args + "; }")
    run_npc_event(npc, "created", None, None)
    assert getattr(npc, "shape", None) == expected


def test_timevar2_is_unix_seconds_and_playerfreezetime_counts_down():
    npc = make_npc(
        "if (created) { this.now=timevar2; freezeplayer 2;"
        " this.left=playerfreezetime; }"
    )
    player = FakePlayer()
    before = int(time.time())
    run_npc_event(npc, "created", None, player)
    assert before <= npc.gs1_scopes["this"]["now"] <= int(time.time())
    assert 0 < npc.gs1_scopes["this"]["left"] <= 2
    assert player.is_frozen is True

    npc.gs1_program = compile_gs1(
        "if (created) { unfreezeplayer; this.left=playerfreezetime; }"
    )
    run_npc_event(npc, "created", None, player)
    assert npc.gs1_scopes["this"]["left"] == -1


def test_player_glovepower_uses_player_wire_scale():
    npc = make_npc(
        "if (created) { glovepower=1; this.playerpower=playerglovepower;"
        " this.npcpower=glovepower; }"
    )
    player = FakePlayer()
    player.glove_power = 2
    run_npc_event(npc, "created", None, player)
    assert npc.gs1_scopes["this"]["playerpower"] == 2
    assert npc.gs1_scopes["this"]["npcpower"] == 1
    assert npc.glove_power == 1


def test_dontblock_and_blockagain_toggle_noblock_wire_flag():
    from pygserver.protocol.constants import NPCPROP
    npc = make_npc("if (created) { dontblock; }")
    run_npc_event(npc, "created", None, FakePlayer())
    assert npc.block_flags & 0x01
    assert npc._dirty is True
    # BLOCKFLAGS (prop 14) rides in the NPC props sent to clients.
    packet = npc.build_props_packet()
    assert bytes([NPCPROP.BLOCKFLAGS + 32, 1 + 32]) in packet

    npc.gs1_program = compile_gs1("if (created) { blockagain; }")
    run_npc_event(npc, "created", None, FakePlayer())
    assert not npc.block_flags & 0x01


def test_blocking_npc_keeps_block_flags_clear():
    npc = make_npc("if (created) { setimg a.png; }")
    run_npc_event(npc, "created", None, FakePlayer())
    assert npc.block_flags == 0


def test_new_accounts_start_with_bare_hand_glove_power():
    from pygserver.account import Account
    assert Account(account_name="x").glove_power == 1
    assert Account.from_dict({"account_name": "x", "glove_power": 0}).glove_power == 1
