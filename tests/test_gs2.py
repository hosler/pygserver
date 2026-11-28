"""GS2 clientside compilation and bytecode-serving tests.

The wire-format cases decode packets the way pyReborn does (strip the packet id
and the trailing frame newline, then read the header/bytecode) rather than
importing pyReborn, since pygserver's CI only checks out reborn-protocol.
"""

import asyncio
import zlib
from pathlib import Path

import pytest
from reborn_protocol.gs2.detect import looks_like_gs2

from pygserver.gs2 import (
    GS2Compiler,
    GS2Script,
    GS2ScriptManager,
    minify,
    parse_gani_file,
    parse_weapon_file,
    split_clientside,
    to_csv,
)
from pygserver.protocol.constants import PLO
from pygserver.protocol.packets import (
    PacketBuilder,
    build_class_bytecode,
    build_load_script_header,
    build_npc_weapon_script,
    build_npc_weapon_add_scripted,
    build_raw_data_announcement,
)

WEAPON_FIXTURE = Path(__file__).parent.parent / "weapons" / "weaponqa%095gs2vm.txt"
CLASS_FIXTURE = Path(__file__).parent.parent / "scripts" / "qa_gs2vmclass.txt"

# Bytecode stand-in that contains 0x0a in several places: the exact shape that
# truncates when PLO_WEAPONBYTECODE2 is sent without PLO_RAWDATA framing.
BINARY_BYTECODE = bytes(range(256)) * 3

#: A PLO_RAWDATA announcement is always [gchar id][gint3 size][\n].
ANNOUNCEMENT_SIZE = len(build_raw_data_announcement(0))


class FakePlayer:
    """Collects what would go on the wire."""

    id = 7

    def __init__(self):
        self.sent = []

    async def send_raw(self, data: bytes):
        self.sent.append(data)


def strip_frame(packet: bytes, expected_id: int) -> bytes:
    """Undo the client's raw-data unwrapping: drop the id and trailing '\\n'."""
    assert packet[0] == expected_id + 32
    assert packet[-1:] == b"\n"
    return packet[1:-1]


def read_gshort(data: bytes, pos: int) -> int:
    return ((data[pos] - 32) << 7) + (data[pos + 1] - 32)


def run(coro):
    """Drive one coroutine to completion (pytest-asyncio is an optional dev dep
    and the rest of this suite is synchronous)."""
    return asyncio.new_event_loop().run_until_complete(coro)


# =============================================================================
# Source splitting
# =============================================================================

def test_minify_drops_comments_but_keeps_directives():
    src = "a = 1; // trailing\n\n  //#CLIENTSIDE\n  b = 2;\n/* block\ncomment */\nc = 3;\n"

    # Two Script::minify quirks reproduced deliberately: only lines past the
    # marker get trimmed, and block comments are cut after the lines have been
    # joined, so removing one can leave a blank line behind.
    assert minify(src) == "a = 1; \n//#CLIENTSIDE\nb = 2;\n\nc = 3;"


def test_split_keeps_only_the_clientside_half():
    serverside, clientside = split_clientside(
        "setplayerprop #s,hi;\n//#CLIENTSIDE\nfunction onCreated() { x = 1; }\n")

    assert serverside == "setplayerprop #s,hi;"
    assert clientside == "function onCreated() { x = 1; }"


def test_split_without_marker_is_whole_clientside():
    serverside, clientside = split_clientside("function onCreated() { x = 1; }\n")

    assert serverside == ""
    assert clientside == "function onCreated() { x = 1; }"


def test_split_marker_on_the_last_line_yields_empty_clientside():
    assert split_clientside("x = 1;\n//#CLIENTSIDE") == ("x = 1;", "")


# =============================================================================
# Weapon files and headers
# =============================================================================

def test_parse_weapon_file():
    name, image, script = parse_weapon_file(WEAPON_FIXTURE.read_text(encoding="latin-1"))

    assert (name, image) == ("qa_gs2vm", "qa.png")
    assert "function qaJoinHelper(n)" in script
    assert "SCRIPTEND" not in script


def test_parse_weapon_file_rejects_a_missing_magic_line():
    assert parse_weapon_file("REALNAME nope\n") is None


def test_to_csv_quotes_and_doubles_only_complex_fields():
    assert to_csv(["weapon", "name", "1"]) == "weapon,name,1"
    assert to_csv(['a,b']) == '"a,b"'
    assert to_csv(['a"b\\c']) == '"a""b\\\\c"'


def test_weapon_header_carries_a_decimal_crc_and_class_a_gint5_one():
    weapon = GS2Script(kind="weapon", name="w", bytecode=BINARY_BYTECODE)
    weapon.build_headers("script body")
    klass = GS2Script(kind="class", name="c")
    klass.build_headers("script body")

    assert weapon.header_with_crc == weapon.header + "," + str(weapon.checksum)
    assert weapon.header_with_crc.rsplit(",", 1)[1].isdigit()
    assert weapon.checksum == zlib.crc32(BINARY_BYTECODE) & 0xffffffff
    assert weapon.checksum != zlib.crc32(b"script body") & 0xffffffff
    assert klass.checksum == zlib.crc32(b"script body") & 0xffffffff
    assert weapon.des_key == klass.des_key
    # ScriptClass.cpp:54-69: the bytecode header has no CRC; the
    # PLO_LOADSCRIPT one adds a GINT5 checksum.
    # toCSV quotes a field holding a byte outside 32..126 (StringUtils.h:984).
    assert klass.header == to_csv(["class", "c", "1", klass.des_key])
    assert klass.header_with_crc.startswith(klass.header + ",")
    assert len(klass.header_with_crc[len(klass.header) + 1:].strip('"')) == 5


def test_weapon_without_bytecode_has_zero_crc():
    weapon = GS2Script(kind="weapon", name="empty")
    weapon.build_headers("nonempty source")

    assert weapon.checksum == 0
    assert weapon.header_with_crc == weapon.header + ",0"


@pytest.mark.parametrize('classes', ['', 'helpers,shared'])
def test_compiled_weapon_class_property_is_present_only_when_nonempty(classes):
    from pygserver.protocol.constants import NPCPROP
    expected = (PacketBuilder().write_gchar(PLO.NPCWEAPONADD)
                .write_gstring("wand").write_gchar(NPCPROP.IMAGE)
                .write_gstring("wand.png"))
    if classes:
        expected.write_gchar(NPCPROP.CLASS).write_gstring_short(classes)

    assert build_npc_weapon_add_scripted("wand", "wand.png", classes) == (
        expected.write_newline().build())


# =============================================================================
# Wire format
# =============================================================================

def test_weapon_script_packet_survives_newlines_in_the_bytecode():
    packet = build_npc_weapon_script("weapon,qa,1,key", BINARY_BYTECODE)
    announcement = build_raw_data_announcement(len(packet))

    # The announcement is what makes the newline-bearing payload survive: the
    # client takes exactly this many bytes instead of reading to the first \n.
    assert announcement[0] == PLO.RAWDATA + 32
    size = (((announcement[1] - 32) << 14) + ((announcement[2] - 32) << 7)
            + (announcement[3] - 32))
    assert size == len(packet)

    body = strip_frame(packet, PLO.WEAPONBYTECODE2)
    header_len = read_gshort(body, 0)
    assert body[2:2 + header_len] == b"weapon,qa,1,key"
    assert body[2 + header_len:] == BINARY_BYTECODE


def test_v4_class_bytecode_packet_round_trips():
    # PLO_CLASSBYTECODE {GCHAR len}{name}{bytecode} (ScriptClass.cpp:96).
    packet = build_class_bytecode("qa", BINARY_BYTECODE)

    body = strip_frame(packet, PLO.CLASSBYTECODE)
    name_len = body[0] - 32
    assert body[1:1 + name_len] == b"qa"
    assert body[1 + name_len:] == BINARY_BYTECODE


def test_load_script_header_packet_is_bare_csv():
    packet = build_load_script_header("weapon,qa,1,key,123")

    assert strip_frame(packet, PLO.LOADSCRIPT) == b"weapon,qa,1,key,123"


# =============================================================================
# Manager
# =============================================================================

class FakeConfig:
    def __init__(self, weapons_dir):
        self.weapons_dir = str(weapons_dir)
        self.serverside = True


class FakeFileSystem:
    """Only the read_file() lookup GS2ScriptManager uses to find ganis."""

    def __init__(self, directory):
        self.directory = Path(directory)

    def read_file(self, filename):
        path = self.directory / filename
        return path.read_bytes() if path.is_file() else None


class FakeServer:
    def __init__(self, weapons_dir, gani_dir=None):
        self.config = FakeConfig(weapons_dir)
        self.filesystem = FakeFileSystem(gani_dir) if gani_dir else None


def make_manager(tmp_path, compiler_available=True):
    (tmp_path / "weapons").mkdir(exist_ok=True)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    manager = GS2ScriptManager(
        FakeServer(tmp_path / "weapons", tmp_path / "gani"), str(tmp_path))
    if not compiler_available:
        manager.compiler.binary = None
    return manager


def write_fixtures(tmp_path):
    (tmp_path / "weapons").mkdir(exist_ok=True)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "weapons" / WEAPON_FIXTURE.name).write_bytes(WEAPON_FIXTURE.read_bytes())
    (tmp_path / "scripts" / CLASS_FIXTURE.name).write_bytes(CLASS_FIXTURE.read_bytes())


@pytest.mark.skipif(GS2Compiler().available is False,
                    reason="gs2test compiler not built")
def test_load_compiles_the_shipped_fixtures(tmp_path):
    write_fixtures(tmp_path)
    manager = make_manager(tmp_path)

    manager.load()

    weapon = manager.get_weapon("QA_GS2VM")     # lookup is case-insensitive
    assert weapon is not None and weapon.bytecode
    assert manager.get_class("qa_gs2vmclass").bytecode
    # The container's function table is the proof it really compiled.
    from reborn_protocol.gs2.container import parse_container
    assert {f.name for f in parse_container(weapon.bytecode).functions} == {
        "onCreated", "onTimeout", "onActionqa2relay", "qaSend", "qaJoinHelper"}


@pytest.mark.skipif(GS2Compiler().available is False,
                    reason="gs2test compiler not built")
def test_a_gs1_weapon_loads_without_bytecode_and_is_served_as_text(tmp_path):
    (tmp_path / "weapons").mkdir()
    (tmp_path / "weapons" / "weapongs1only.txt").write_text(
        "GRAWP001\nREALNAME gs1only\nIMAGE w.png\nSCRIPT\n//#CLIENTSIDE\n"
        "if (playerenters) { setstring gr.x,#v(playerx); }\nSCRIPTEND\n")
    manager = make_manager(tmp_path)
    player = FakePlayer()

    manager.load()

    assert manager.get_weapon("gs1only").bytecode == b""
    assert run(manager.send_weapon_bytecode(player, "gs1only")) is False
    assert run(manager.announce_weapon(player, "gs1only")) is True
    assert b"if (playerenters)" in player.sent[0]


def test_precompiled_bytecode_is_used_when_no_compiler_is_available(tmp_path):
    write_fixtures(tmp_path)
    (tmp_path / "weapons" / "weaponqa%095gs2vm.gs2bc").write_bytes(BINARY_BYTECODE)
    manager = make_manager(tmp_path, compiler_available=False)

    manager.load()

    assert manager.get_weapon("qa_gs2vm").bytecode == BINARY_BYTECODE
    assert manager.get_class("qa_gs2vmclass").bytecode == b""


def test_stale_cached_bytecode_is_ignored(tmp_path):
    write_fixtures(tmp_path)
    source = tmp_path / "weapons" / "weaponqa%095gs2vm.txt"
    cache = tmp_path / "weapons" / "weaponqa%095gs2vm.gs2bc"
    cache.write_bytes(BINARY_BYTECODE)
    import os
    os.utime(cache, (0, 0))
    manager = make_manager(tmp_path, compiler_available=False)

    manager.load()

    assert manager.get_weapon("qa_gs2vm").bytecode == b""
    assert source.exists()


def test_send_weapon_bytecode_announces_the_packet_length(tmp_path):
    write_fixtures(tmp_path)
    (tmp_path / "weapons" / "weaponqa%095gs2vm.gs2bc").write_bytes(BINARY_BYTECODE)
    manager = make_manager(tmp_path, compiler_available=False)
    manager.load()
    player = FakePlayer()

    assert run(manager.send_weapon_bytecode(player, "qa_gs2vm")) is True

    stream = b"".join(player.sent)
    announcement = build_raw_data_announcement(len(stream) - ANNOUNCEMENT_SIZE)
    assert stream.startswith(announcement)
    packet = stream[ANNOUNCEMENT_SIZE:]
    assert packet[0] == PLO.WEAPONBYTECODE2 + 32
    assert packet.endswith(BINARY_BYTECODE + b"\n")


def test_weapon_load_and_upsert_recompute_bytecode_crc(tmp_path):
    write_fixtures(tmp_path)
    manager = make_manager(tmp_path, compiler_available=False)
    compiled = iter([b"first bytecode", b"replacement bytecode"])
    manager.compiler.compile = lambda source, name: next(compiled)
    path = tmp_path / "weapons" / WEAPON_FIXTURE.name
    manager._load_file(path, 'weapon')
    first = manager.get_weapon("qa_gs2vm")

    assert first.checksum == zlib.crc32(b"first bytecode") & 0xffffffff
    assert first.header_with_crc.endswith("," + str(first.checksum))

    replacement = manager.upsert_weapon(
        "qa_gs2vm", "new.png", "function onCreated() { this.x = 2; }")

    assert replacement.checksum == zlib.crc32(b"replacement bytecode") & 0xffffffff
    assert replacement.checksum != first.checksum
    assert replacement.checksum != zlib.crc32(replacement.source.encode()) & 0xffffffff
    assert replacement.header_with_crc.endswith("," + str(replacement.checksum))


def test_toweapons_upsert_rebuilds_empty_bytecode_crc(tmp_path):
    manager = make_manager(tmp_path, compiler_available=False)
    first = manager.upsert_classic_weapon("wand", "", "if (weaponfired) { show; }")
    second = manager.upsert_classic_weapon("wand", "", "if (weaponfired) { hide; }")

    assert second is not first
    assert first.checksum == second.checksum == 0
    assert second.header_with_crc == second.header + ",0"
    assert first.des_key != second.des_key


def test_explicit_classic_weapon_keeps_function_source(tmp_path):
    from pygserver.protocol.packets import build_npc_weapon_add
    manager = make_manager(tmp_path, compiler_available=False)
    source = 'function onCreated() { message hello; }'
    weapon = manager.upsert_classic_weapon('classic', '', source)
    player = FakePlayer()

    assert run(manager.announce_weapon(player, weapon.name))

    assert weapon.clientside == source
    assert player.sent == [build_npc_weapon_add('classic', '', source)]


@pytest.mark.parametrize('serverside', [False, True])
@pytest.mark.parametrize('directory', [
    'Preagonal/graal-bomber-gs1/weapons',
    'Preagonal/graal-gta/weapons',
], ids=['bomber', 'city'])
def test_reference_classic_weapons_keep_clientside_source(
        tmp_path, serverside, directory):
    directory = Path(__file__).resolve().parents[2] / directory
    if not directory.is_dir():
        pytest.skip('reference weapon directory is absent')
    manager = make_manager(tmp_path, compiler_available=False)
    manager.server.config.serverside = serverside
    manager.compiler.compile = lambda source, name: None
    paths = sorted(directory.iterdir())
    assert paths

    for path in paths:
        if not path.is_file():
            continue
        parsed = parse_weapon_file(path.read_text(encoding='latin-1'))
        if parsed is None:
            continue
        name, _, source = parsed
        _, clientside = split_clientside(source)
        manager._load_file(path, 'weapon')
        weapon = manager.get_weapon(name)
        assert weapon is not None, path.name
        if clientside and (not serverside or not looks_like_gs2(clientside)):
            assert weapon.clientside == clientside, path.name


@pytest.mark.parametrize('serverside', [False, True])
def test_classic_function_weapon_survives_save_and_reload(tmp_path, serverside):
    manager = make_manager(tmp_path, compiler_available=False)
    manager.server.config.serverside = serverside
    source = ('//#CLIENTSIDE\nif (weaponfired) { cast(); }\n'
              'function cast() { message hello; }')
    assert not looks_like_gs2(source)
    original = manager.upsert_classic_weapon('wand', 'wand.png', source)
    manager.load()
    reloaded = manager.get_weapon('wand')

    assert reloaded is not original
    assert reloaded.clientside == original.clientside == split_clientside(source)[1]


@pytest.mark.parametrize('cached', [False, True])
def test_without_npc_server_keeps_gs2_source_and_skips_compilation(
        tmp_path, cached):
    from unittest.mock import Mock
    write_fixtures(tmp_path)
    if cached:
        (tmp_path / 'weapons' / WEAPON_FIXTURE.name).with_suffix('.gs2bc').write_bytes(
            BINARY_BYTECODE)
    manager = make_manager(tmp_path, compiler_available=False)
    manager.server.config.serverside = False
    manager.compiler.compile = Mock(return_value=None)

    manager.load()

    for script in [manager.get_weapon('qa_gs2vm'), manager.get_class('qa_gs2vmclass')]:
        assert looks_like_gs2(script.clientside)
        assert script.clientside == split_clientside(script.source)[1]
        assert script.bytecode == b''
    manager.compiler.compile.assert_not_called()


@pytest.mark.parametrize('compiler_available', [True, False])
def test_failed_gs2_compile_sends_empty_weapon_and_no_class_source(
        tmp_path, compiler_available):
    from pygserver.protocol.packets import build_npc_weapon_add
    write_fixtures(tmp_path)
    manager = make_manager(tmp_path, compiler_available=compiler_available)
    assert manager.server.config.serverside is True
    manager.compiler.compile = lambda source, name: None

    manager.load()
    weapon = manager.get_weapon("qa_gs2vm")
    klass = manager.get_class("qa_gs2vmclass")
    player = FakePlayer()
    assert run(manager.announce_weapon(player, weapon.name))
    run(manager.send_class_bytecode(player, klass.name))

    assert weapon.bytecode == klass.bytecode == b""
    assert weapon.clientside == klass.clientside == ''
    assert weapon.checksum == 0
    assert player.sent == [build_npc_weapon_add(weapon.name, weapon.image, '')]
    assert b'function' not in b''.join(player.sent)


@pytest.mark.parametrize('source', [
    'if (weaponfired) { setani cast; }',
    'if (weaponfired) { message function onCreated(); }',
])
def test_gs1_weapon_retains_source_when_gs2_compiler_rejects_it(tmp_path, source):
    from pygserver.protocol.packets import build_npc_weapon_add
    manager = make_manager(tmp_path, compiler_available=False)
    manager.compiler.compile = lambda source, name: None

    weapon = manager.upsert_weapon('classic', 'wand.png', source)
    player = FakePlayer()
    assert run(manager.announce_weapon(player, weapon.name))

    assert weapon.clientside == source
    assert player.sent == [build_npc_weapon_add('classic', 'wand.png', source)]


def test_failed_recompile_removes_old_weapon_bytecode_and_crc(tmp_path):
    manager = make_manager(tmp_path, compiler_available=False)
    manager.compiler.compile = lambda source, name: BINARY_BYTECODE
    first = manager.upsert_weapon('wand', '', 'function onCreated() { show(); }')
    manager.compiler.compile = lambda source, name: None

    second = manager.upsert_weapon('wand', '', 'function onCreated() { hide(); }')
    player = FakePlayer()
    assert run(manager.announce_weapon(player, second.name))

    assert first.bytecode == BINARY_BYTECODE
    assert second.bytecode == b''
    assert second.checksum == 0
    assert second.header_with_crc.endswith(',0')
    assert second.clientside == ''
    assert b'function' not in b''.join(player.sent)


def test_unknown_weapon_is_not_answered(tmp_path):
    manager = make_manager(tmp_path, compiler_available=False)
    manager.load()
    player = FakePlayer()

    assert run(manager.send_weapon_bytecode(player, "nosuchweapon")) is False
    assert player.sent == []


def test_unknown_class_gets_the_empty_bytecode_stub(tmp_path):
    manager = make_manager(tmp_path, compiler_available=False)
    manager.load()
    player = FakePlayer()

    run(manager.send_class_bytecode(player, "nosuchclass"))

    # PlayerClientPackets.cpp:1597-1608: save flag 0, ten and five spaces.
    body = strip_frame(player.sent[0], PLO.WEAPONBYTECODE2)
    header_len = read_gshort(body, 0)
    assert body[2:2 + header_len] == b"class,nosuchclass,0," + b" " * 10 + b"," + b" " * 5
    assert body[2 + header_len:] == b""


def test_unknown_class_for_a_v4_client_is_a_bare_class_bytecode(tmp_path):
    manager = make_manager(tmp_path, compiler_available=False)
    manager.load()
    player = FakePlayer()
    player.client_version = 4.208

    run(manager.send_class_bytecode(player, "nosuchclass"))

    packet = player.sent[0]
    framed = packet[ANNOUNCEMENT_SIZE:]
    assert packet.startswith(build_raw_data_announcement(len(framed)))
    assert strip_frame(framed, PLO.CLASSBYTECODE) == b"\x2bnosuchclass"


def test_class_update_without_npc_server_is_not_answered(tmp_path):
    manager = make_manager(tmp_path, compiler_available=False)
    manager.load()
    manager.server.config.serverside = False
    player = FakePlayer()

    run(manager.send_class_bytecode(player, "nosuchclass"))

    assert player.sent == []


def test_matching_class_checksum_sends_nothing(tmp_path):
    write_fixtures(tmp_path)
    (tmp_path / "scripts" / "qa_gs2vmclass.gs2bc").write_bytes(BINARY_BYTECODE)
    manager = make_manager(tmp_path, compiler_available=False)
    manager.load()
    script = manager.get_class("qa_gs2vmclass")
    player = FakePlayer()

    # A matching checksum registers the class again: PLO_LOADSCRIPT with the
    # CRC header (ScriptClass::registerWithPlayer, ScriptClass.cpp:72-84).
    run(manager.send_class_bytecode(player, "qa_gs2vmclass", script.checksum))
    assert player.sent == [build_load_script_header(script.header_with_crc)]

    # Otherwise the bytecode as PLO_HEADEREDBYTECODE (140) in PLO_RAWDATA.
    player.sent.clear()
    run(manager.send_class_bytecode(player, "qa_gs2vmclass", 0))
    assert len(player.sent) == 1
    framed = player.sent[0][ANNOUNCEMENT_SIZE:]
    body = strip_frame(framed, PLO.WEAPONBYTECODE2)
    header_len = read_gshort(body, 0)
    assert body[2:2 + header_len] == script.header.encode("latin-1")
    assert body[2 + header_len:] == BINARY_BYTECODE


def test_class_without_bytecode_sends_no_source_with_empty_cache(tmp_path):
    (tmp_path / "weapons").mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    source = 'if (created) { this.answer = 42; }\n'
    path = scripts / "classicclass.txt"
    path.write_text(source, encoding="latin-1")
    cache = path.with_suffix(".gs2bc")
    cache.write_bytes(b"")
    import os
    os.utime(cache, (path.stat().st_mtime + 1,) * 2)
    manager = make_manager(tmp_path, compiler_available=False)
    manager.load()
    player = FakePlayer()

    run(manager.send_class_bytecode(player, "classicclass", 0))

    assert manager.get_class("classicclass").bytecode == b""
    assert player.sent == []


def test_announce_weapon_sends_the_add_then_the_header(tmp_path):
    write_fixtures(tmp_path)
    (tmp_path / "weapons" / "weaponqa%095gs2vm.gs2bc").write_bytes(BINARY_BYTECODE)
    manager = make_manager(tmp_path, compiler_available=False)
    manager.load()
    player = FakePlayer()

    assert run(manager.announce_weapon(player, "qa_gs2vm")) is True

    assert player.sent[0][0] == PLO.NPCWEAPONADD + 32
    header = strip_frame(player.sent[1], PLO.LOADSCRIPT)
    assert header.startswith(b"weapon,qa_gs2vm,1,")


def test_missing_directories_are_not_an_error(tmp_path):
    manager = GS2ScriptManager(FakeServer(tmp_path / "nowhere"), str(tmp_path))

    manager.load()

    assert manager.weapons == {} and manager.classes == {}


# =============================================================================
# Ganis
# =============================================================================

GANI_FIXTURE = (
    "GANI0001\n"
    "SPRITE 200 BODY 0 0 32 32 body up\n"
    "SETBACKTO idle\n"
    "SCRIPT\n"
    "//#CLIENTSIDE\n"
    "function onPlayerEnters() { this.qa = 1; }\n"
    "SCRIPTEND\n"
    "ANI\n  0 12 34\nANIEND\n"
)


def write_gani(tmp_path, name, text=GANI_FIXTURE):
    (tmp_path / "gani").mkdir(exist_ok=True)
    (tmp_path / "gani" / f"{name}.gani").write_text(text, encoding="latin-1")


def test_parse_gani_file_takes_setbackto_and_the_script_block():
    setbackto, script = parse_gani_file(GANI_FIXTURE)

    assert setbackto == "idle"
    # The marker line stays in: a gani has no serverside half to split off.
    assert script == "//#CLIENTSIDE\nfunction onPlayerEnters() { this.qa = 1; }"


def test_parse_gani_file_without_a_script_block():
    assert parse_gani_file("SPRITE 200 BODY 0 0 32 32\nCONTINUOUS\n") == ("", "")


@pytest.mark.skipif(GS2Compiler().available is False,
                    reason="gs2test compiler not built")
def test_gani_bytecode_is_framed_and_followed_by_loadgani(tmp_path):
    write_gani(tmp_path, "qa_gani")
    manager = make_manager(tmp_path)
    player = FakePlayer()

    run(manager.send_gani(player, "qa_gani"))

    stream = b"".join(player.sent[:-1])
    packet = stream[ANNOUNCEMENT_SIZE:]
    assert stream.startswith(build_raw_data_announcement(len(packet)))
    body = strip_frame(packet, PLO.GANISCRIPT)
    name_len = body[0] - 32
    assert body[1:1 + name_len] == b"qa_gani"
    # A real GS2 container, not the gani text that used to be posted into this
    # bytecode-only packet.
    from reborn_protocol.gs2.container import parse_container
    assert {f.name for f in parse_container(body[1 + name_len:]).functions} == {
        "onPlayerEnters"}

    load = strip_frame(player.sent[-1], PLO.LOADGANI)
    assert load == b"\x27qa_gani\"SETBACKTO idle\""


@pytest.mark.skipif(GS2Compiler().available is False,
                    reason="gs2test compiler not built")
def test_matching_gani_checksum_sends_only_the_loadgani(tmp_path):
    write_gani(tmp_path, "qa_gani")
    manager = make_manager(tmp_path)
    gani = manager.get_gani("qa_gani")
    player = FakePlayer()

    run(manager.send_gani(player, "qa_gani", gani.checksum))

    assert len(player.sent) == 1
    assert player.sent[0][0] == PLO.LOADGANI + 32


def test_scriptless_gani_gets_the_loadgani_only(tmp_path):
    write_gani(tmp_path, "qa_plain", "GANI0001\nSETBACKTO walk\nSPRITE 200 BODY 0 0 32 32\n")
    manager = make_manager(tmp_path)
    player = FakePlayer()

    run(manager.send_gani(player, "qa_plain"))

    assert strip_frame(player.sent[0], PLO.LOADGANI).endswith(b'"SETBACKTO walk"')
    assert len(player.sent) == 1


def test_unknown_gani_gets_a_bare_loadgani(tmp_path):
    """bf16e98e: a gani the server cannot load is answered with PLO_LOADGANI
    naming it and no override list (PlayerClientPackets.cpp:1546-1551)."""
    manager = make_manager(tmp_path)
    player = FakePlayer()

    run(manager.send_gani(player, "nosuchgani"))

    assert player.sent == [bytes([PLO.LOADGANI + 32, 10 + 32]) + b"nosuchgani\n"]
    assert manager.ganis == {}       # misses are never cached


def test_a_default_gani_gets_a_bare_loadgani_without_a_lookup(tmp_path):
    """DefaultGanis (PlayerClient.h:44-49): checked by the lower-cased file
    name before any lookup (PlayerClientPackets.cpp:1539-1543); the reply
    names the gani as the client wrote it."""
    write_gani(tmp_path, "walk")
    manager = make_manager(tmp_path)
    player = FakePlayer()

    run(manager.send_gani(player, "Walk"))

    assert player.sent == [bytes([PLO.LOADGANI + 32, 4 + 32]) + b"Walk\n"]
    assert manager.ganis == {}


def test_a_gani_without_the_header_line_is_not_loaded(tmp_path):
    """GameAni::load (GameAni.cpp:36-38): GANI0001 or GANI0002 first."""
    write_gani(tmp_path, "qa_bad", "SETBACKTO walk\n")
    write_gani(tmp_path, "qa_movie", "GANI0002\r\nSETBACKTO  sit stand \n")
    manager = make_manager(tmp_path, compiler_available=False)

    assert manager.get_gani("qa_bad") is None
    assert manager.get_gani("qa_movie").setbackto == "sit stand"


def test_setbackto_is_force_quoted_csv():
    from pygserver.protocol.packets import build_load_gani
    packet = build_load_gani("g", 'a"b\\c')
    assert strip_frame(packet, PLO.LOADGANI) == b'!g"SETBACKTO a""b\\\\c"'


def test_the_gani_flags_follow_the_reference_parse():
    from pygserver.gs2 import parse_gani
    info = parse_gani("GANI0001\nCONTINUOUS\nLOOP 0\nSINGLEDIRECTION 2\n"
                      "ANI\nCONTINUOUS 0\nANIEND\n")
    assert (info["continuous"], info["loop"], info["singledirection"]) == (
        True, False, True)


def test_gani_lookup_strips_a_trailing_suffix_and_caches_the_hit(tmp_path):
    """The client asks by bare name, but PLO_GANISCRIPT must never carry the
    suffix either (GameAni::getBytecodePacket strips it)."""
    write_gani(tmp_path, "qa_gani")
    manager = make_manager(tmp_path, compiler_available=False)

    assert manager.get_gani("qa_gani.gani").name == "qa_gani"
    assert manager.get_gani("qa_gani") is manager.get_gani("QA_GANI")


def test_update_gani_handler_skips_the_leading_crc(tmp_path):
    """PLI_UPDATEGANI is [GINT5 crc][name]; reading the whole payload as the
    name prefixed it with 5 bytes of checksum and every lookup missed."""
    from unittest.mock import AsyncMock, MagicMock

    from pygserver.player import Player
    from pygserver.protocol.packets import PacketBuilder

    write_gani(tmp_path, "qa_gani")
    manager = make_manager(tmp_path, compiler_available=False)
    server = MagicMock()
    server.gs2_manager = manager
    player = Player(server, 1, AsyncMock(), MagicMock())
    player.send_raw = AsyncMock()

    payload = PacketBuilder().write_gint5(12345).write_string("qa_gani").build()
    run(player._handle_update_gani(payload))

    assert player.send_raw.await_count == 1
    assert player.send_raw.await_args[0][0][0] == PLO.LOADGANI + 32
