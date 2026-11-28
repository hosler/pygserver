"""
pygserver.gs2 - GS2 clientside bytecode: compile on load, serve on request.

pygserver's own scripting is Python/GS1, so the serverside half of a script is
none of this module's business. What it does is take the `//#CLIENTSIDE` half of
a weapon or script-class source, hand it to the real GServer-v2 GS2 compiler
(`gs2test`, the same binary reborn-protocol's compiler-conformance test pins),
and hold the resulting bytecode ready for PLI_UPDATESCRIPT / PLI_UPDATECLASS.

The compiler is optional. Without bytecode, classic GS1 weapons retain their
source text; failed GS2 scripts have no clientside payload.

Animation scripts go the same way: a .gani's SCRIPT block is compiled whole and
served as PLO_GANISCRIPT bytecode (server/src/animation/GameAni.cpp).

Splitting and header/checksum layout follow GServer-v2's own implementation
(server/src/scripting/Script.cpp minify()/split(), server/src/object/Weapon.cpp
setScript(), server/src/scripting/ScriptClass.cpp setScript()).
"""

import logging
import os
import tempfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from reborn_protocol.gs2.compiler import Gs2Compiler as GS2Compiler, find_compiler
from reborn_protocol.gs2.detect import looks_like_gs2

from .text_safety import strip_control_chars
from .protocol.packets import (
    build_default_weapon,
    build_gani_script,
    build_load_gani,
    build_class_bytecode,
    build_load_script_header,
    build_npc_weapon_add,
    build_npc_weapon_add_scripted,
    build_npc_weapon_script,
    build_raw_data_announcement,
)

if TYPE_CHECKING:
    from .player import Player
    from .server import GameServer

logger = logging.getLogger(__name__)

CLIENTSIDE_MARKER = "//#CLIENTSIDE"

#: Empty-bytecode header the client gets for a class it asked for and we don't
#: have; without it a weapon's join() of a missing class never settles
#: (msgPLI_UPDATECLASS, PlayerClientPackets.cpp:1597-1608: PLO_HEADEREDBYTECODE
#: with save flag 0, which keeps the client from caching it).
_ZERO_KEY = "\x20" * 10
_ZERO_CRC = "\x20" * 5


# =============================================================================
# Source splitting
# =============================================================================

def minify(source: str) -> str:
    """Strip comments and blank lines from a script source.

    Line trimming only kicks in past the clientside marker, matching
    Script::minify: serverside code is fed to a compiler that may care about
    leading whitespace, clientside code is not.
    """
    lines: List[str] = []
    in_serverside = True
    for line in source.split('\n'):
        if line.endswith('\r'):
            line = line[:-1]
        comment = line.find('//')
        if comment != -1:
            if comment + 2 < len(line) and line[comment + 2] != '#':
                line = line[:comment]
            elif CLIENTSIDE_MARKER in line:
                in_serverside = False
        if not in_serverside:
            line = line.strip()
        if line:
            lines.append(line)

    minified = '\n'.join(lines)
    start = 0
    while True:
        start = minified.find('/*', start)
        if start == -1:
            break
        end = minified.find('*/', start)
        if end == -1:
            break
        minified = minified[:start] + minified[end + 2:]
    return minified.strip()


# =============================================================================
# Engine choice
# =============================================================================
#
# Per script half the reference picks an engine in ScriptSystem.cpp:82-130
# (client) / 134-172 (server) (origin/beta4): the target's default engine,
# replaced by the first line of the half when that line is `//#<engine>`.
# pygserver has no per-target default engines, only two compilers (GS1 text
# interpreter, GS2 bytecode), so the order here is:
#   1. a `//#GS1` / `//#GS2` first line (case-insensitive);
#   2. the `default_scriptengine_client|_server` option, else
#      `default_scriptengine` (the reference's own fallback order, :60-62),
#      when it names gs1 or gs2;
#   3. otherwise None: the caller keeps its source-shape detection.
# Any other `//#xxx` first line is not an engine header: the reference would
# drop such a half (ENGINE_NOT_FOUND); we keep the script.

_ENGINE_NAMES = ("gs1", "gs2")


def engine_header(half: str) -> Optional[str]:
    """The `//#GS1` / `//#GS2` engine named by a half's first line, or None.

    Plain comments and blank lines ahead of it do not count, as in the
    reference where the half is minified first (Script.cpp minify)."""
    text = minify(half) if half else ""
    if not text.startswith("//#"):
        return None
    name = text.split("\n", 1)[0][3:].strip().lower()
    return name if name in _ENGINE_NAMES else None


def explicit_engine(half: str, target: str, config: Any) -> Optional[str]:
    """Engine forced for a script half by header or option, else None.

    `target` is 'client' or 'server'."""
    header = engine_header(half)
    if header:
        return header
    for key in (f"default_scriptengine_{target}", "default_scriptengine"):
        value = str(getattr(config, key, "") or "").strip().lower()
        if value in _ENGINE_NAMES:
            return value
    return None


def server_half_is_gs2(half: str, kind: str, config: Any) -> bool:
    """True when a server half must not go to the GS1 interpreter.

    With no header or option only script classes are sniffed (an NPC or
    weapon server half has always been taken as GS1)."""
    forced = explicit_engine(half, "server", config)
    if forced:
        return forced == "gs2"
    return kind == "class" and looks_like_gs2(half)


_warned_server_halves: set = set()
_MAX_WARNED_SERVER_HALVES = 256


def note_gs2_server_half(kind: str, who: str, half: str, config: Any):
    """Warn once per script that a server half routed to GS2 by a header or
    option is not executed: pygserver has no GS2 server engine, so such a
    script silently does nothing."""
    if explicit_engine(half, "server", config) != "gs2":
        return
    # Keyed by script identity, not by NPC: a putnpc loop makes a new NPC per
    # call, all with the same source, and must not add an entry and a log
    # line each. Weapons and classes are identified by name.
    key = (kind, "" if kind == "NPC" else who,
           zlib.crc32(half.encode("latin-1", errors="replace")), len(half))
    if key in _warned_server_halves:
        return
    if len(_warned_server_halves) >= _MAX_WARNED_SERVER_HALVES:
        _warned_server_halves.clear()
    _warned_server_halves.add(key)
    logger.warning(
        "%s %s: server half resolves to the GS2 engine (header or "
        "default_scriptengine option); pygserver has no GS2 server engine, so "
        "it will not run", kind, who)


def warn_gs2_server_default(config: Any):
    """One prominent startup warning when the options send every server half
    to GS2, which would switch off all GS1 server scripts."""
    for key in ("default_scriptengine_server", "default_scriptengine"):
        if str(getattr(config, key, "") or "").strip().lower() == "gs2":
            logger.warning(
                "%s = gs2: pygserver has no GS2 server engine, so every "
                "server script without a //#GS1 first line will NOT run. Set "
                "default_scriptengine_server = gs1 (or unset it) to run GS1 "
                "server scripts.", key)
            return


def split_clientside(source: str) -> Tuple[str, str]:
    """Split a minified source into (serverside, clientside) at the marker.

    Unlike Script::split we leave the clientside line terminators as '\\n'
    instead of mangling them to '\\xa7'; that mangling exists for the GS1 text
    wire format, and the compiler's own baseline fixtures are '\\n'-separated.
    """
    minified = minify(source)
    sep = minified.find(CLIENTSIDE_MARKER)
    if sep == -1:
        return '', minified
    end_of_line = minified.find('\n', sep)
    if end_of_line == -1:
        return minified[:sep].strip(), ''
    return minified[:sep].strip(), minified[end_of_line + 1:].strip()


# =============================================================================
# Scripts
# =============================================================================

def to_csv(fields: List[str]) -> str:
    """Join header fields the way string::toCSV does (StringUtils.h:975-1012):
    a field containing a quote, comma, backslash or a byte outside 32..126 is
    wrapped in quotes with quotes and backslashes doubled."""
    parts = []
    for field_value in fields:
        if any(c in '",\\' or not 32 <= ord(c) <= 126 for c in field_value):
            parts.append('"' + ''.join(c * 2 if c in '"\\' else c
                                       for c in field_value) + '"')
        else:
            parts.append(field_value)
    return ','.join(parts)


def parse_csv_tolerant(value: str) -> List[str]:
    """Decode the wire CSV dialect, falling back to a raw comma split.

    Quoted fields double embedded quotes and backslashes.  A malformed quoted
    field is ordinary raw trigger text, never a reason to drop the trigger.
    """
    fields: List[str] = []
    pos = 0
    while pos <= len(value):
        if pos == len(value):
            fields.append("")
            break
        if value[pos] != '"':
            end = value.find(",", pos)
            if end < 0:
                fields.append(value[pos:])
                break
            fields.append(value[pos:end])
            pos = end + 1
            continue

        pos += 1
        field: List[str] = []
        while pos < len(value):
            char = value[pos]
            if char in ('"', '\\') and pos + 1 < len(value) \
                    and value[pos + 1] == char:
                field.append(char)
                pos += 2
                continue
            if char == '"':
                pos += 1
                if pos == len(value):
                    fields.append("".join(field))
                    return fields
                if value[pos] != ",":
                    return value.split(",")
                fields.append("".join(field))
                pos += 1
                break
            field.append(char)
            pos += 1
        else:
            return value.split(",")
    return fields


def _gint5(value: int) -> str:
    return ''.join(chr(((value >> shift) & 0x7F) + 32)
                   for shift in (28, 21, 14, 7, 0))


@dataclass
class GS2Script:
    """One compiled clientside script (a weapon or a script class)."""

    kind: str                       # 'weapon' or 'class'
    name: str
    image: str = ''
    source: str = ''
    clientside: str = ''
    bytecode: bytes = b''
    des_key: str = ''
    checksum: int = 0
    header: str = ''
    header_with_crc: str = ''
    joined_classes: str = ''
    server_program: Optional[Any] = None
    server_runtime: Optional[Any] = None
    source_path: Optional[Path] = None
    #: Last time the weapon's definition changed (Weapon::modTime): the file's
    #: mtime when loaded, the wall clock when created or edited. A level NPC's
    #: toweapons only replaces the weapon when this is older than the level.
    mod_time: float = 0.0

    def build_headers(self, source: str):
        """Derive the DES key from source and build the CRC32 headers.

        Weapons hash bytecode (server/src/object/Weapon.cpp:351-370);
        Classes retain source CRC (server/src/scripting/ScriptClass.cpp:40-42).
        """
        raw = source.encode('latin-1', errors='replace')
        digest = zlib.crc32(raw) & 0xFFFFFFFF
        # GServer keys off std::hash of the source, which we can't reproduce and
        # don't need to: the client only stores the key. Any stable 8 bytes will
        # do, as long as it's the same 10-char two-GINT5 shape.
        self.des_key = _gint5(digest) + _gint5(zlib.adler32(raw) & 0xFFFFFFFF)
        self.checksum = (digest if self.kind == 'class'
                         else zlib.crc32(self.bytecode) & 0xFFFFFFFF)
        parts = [self.kind, self.name, '1', self.des_key]
        if self.kind == 'class':
            # ScriptClass.cpp:54-69: the bytecode packet's header has no CRC,
            # PLO_LOADSCRIPT's adds it as a GINT5.
            self.header = to_csv(parts)
            self.header_with_crc = to_csv(parts + [_gint5(self.checksum)])
        else:
            self.header = to_csv(parts)
            self.header_with_crc = to_csv(parts + [str(self.checksum)])


def _header_value(value: str) -> str:
    """A weapon-file header value (REALNAME/IMAGE) on one line.

    The file is line-oriented, so a line break (or any control character) in a
    name or image would start a new directive, e.g. a SCRIPT block that loads
    on the next restart. Those characters are dropped rather than escaped:
    the format has no escape.
    """
    return strip_control_chars(value)


def parse_weapon_file(text: str) -> Optional[Tuple[str, str, str]]:
    """Parse a GRAWP001 weapon file into (name, image, script).

    Format per Weapon::loadWeapon: a GRAWP001 magic line, then REALNAME/IMAGE
    lines and a SCRIPT block terminated by a bare SCRIPTEND.
    """
    text = text.replace('\r', '')
    lines = text.split('\n')
    if not lines or lines[0] != 'GRAWP001':
        return None

    name = image = ''
    script_lines: List[str] = []
    i = 1
    while i < len(lines):
        line = lines[i]
        i += 1
        command, _, rest = line.partition(' ')
        if command == 'REALNAME':
            name = rest
        elif command == 'IMAGE':
            image = rest
        elif command == 'SCRIPT':
            while i < len(lines):
                line = lines[i]
                i += 1
                if line == 'SCRIPTEND':
                    break
                script_lines.append(line)

    if not name:
        return None
    return name, image, '\n'.join(script_lines)


# =============================================================================
# Ganis
# =============================================================================

@dataclass
class GS2Gani:
    """One .gani's compiled animation script."""

    name: str
    setbackto: str = ''
    script: str = ''
    bytecode: bytes = b''
    checksum: int = 0
    continuous: bool = False


#: GameAni::load (GameAni.cpp:36-38): the first line names the format.
GANI_HEADERS = ("GANI0001", "GANI0002")

#: PlayerClient.h:44-49: ganis every client has; PLI_UPDATEGANI for one of
#: these is answered with a bare PLO_LOADGANI.
DEFAULT_GANIS = frozenset((
    "carried.gani", "carry.gani", "carrystill.gani", "carrypeople.gani",
    "dead.gani", "def.gani", "ghostani.gani", "grab.gani", "gralats.gani",
    "hatoff.gani", "haton.gani", "hidden.gani", "hiddenstill.gani",
    "hurt.gani", "idle.gani", "kick.gani", "lava.gani", "lift.gani",
    "maps1.gani", "maps2.gani", "maps3.gani", "pull.gani", "push.gani",
    "ride.gani", "rideeat.gani", "ridefire.gani", "ridehurt.gani",
    "ridejump.gani", "ridestill.gani", "ridesword.gani", "shoot.gani",
    "sit.gani", "skip.gani", "sleep.gani", "spin.gani", "swim.gani",
    "sword.gani", "walk.gani", "walkslow.gani",
))

_GANI_FLAG_SECTIONS = ("CONTINUOUS", "LOOP", "SINGLEDIRECTION")


def _gani_flag(data: str) -> bool:
    """`data.empty() || !DoubleIsZero(string::toFloat(data))`: a bare keyword
    or a value that reads as a non-zero float (GameAni.cpp:59-70)."""
    if not data:
        return True
    from .config import _float_setting
    return _float_setting(data) != 0.0


def parse_gani(text: str, check_header: bool = True) -> Optional[Dict[str, Any]]:
    """GameAni::load (GameAni.cpp:20-151): None unless the first line is
    GANI0001 or GANI0002. Reads SETBACKTO (the trimmed rest of the line),
    the CONTINUOUS / LOOP / SINGLEDIRECTION flags and the SCRIPT..SCRIPTEND
    block; an ANI section is skipped up to the text ANIEND. Lines are split
    at '\n' with one trailing '\r' dropped (File::readLine); a section is
    the text before the first space of the trimmed line."""
    pos = 0
    size = len(text)

    def read_line() -> str:
        nonlocal pos
        end = text.find('\n', pos)
        if end < 0:
            end = size
        line = text[pos:end]
        pos = min(size, end + 1)
        return line[:-1] if line.endswith('\r') else line

    if check_header and read_line() not in GANI_HEADERS:
        return None
    info: Dict[str, Any] = {"setbackto": "", "script": "",
                            "continuous": False, "loop": False,
                            "singledirection": False}
    while pos < size:
        line = read_line().strip(' \t\r\n\v\f')
        if not line:
            continue
        section, _, data = line.partition(' ')
        section, data = section.strip(), data.strip(' \t\r\n\v\f')
        if section in _GANI_FLAG_SECTIONS:
            info[section.lower()] = _gani_flag(data)
        elif section == "SETBACKTO":
            info["setbackto"] = data
        elif section == "SCRIPT":
            lines = []
            while pos < size:
                body = read_line()
                if body.strip(' \t\r\n\v\f') == "SCRIPTEND":
                    break
                lines.append(body)
            info["script"] = "\n".join(lines)
        elif section == "ANI":
            end = text.find("ANIEND", pos)
            pos = size if end < 0 else end + len("ANIEND")
    return info


def parse_gani_file(text: str) -> Tuple[str, str]:
    """(setbackto, script) of a gani body, header not checked (parse_gani).
    The SCRIPT block is compiled whole, including its `//#CLIENTSIDE` line:
    a gani has no serverside half to split off."""
    info = parse_gani(text, check_header=False)
    return info["setbackto"], info["script"]


# =============================================================================
# Manager
# =============================================================================

class GS2ScriptManager:
    """Loads GS2 weapons/classes off disk and serves their bytecode."""

    def __init__(self, server: 'GameServer', base_path: str = "."):
        self.server = server
        self.base_path = Path(base_path)
        self.compiler = GS2Compiler()
        self.weapons: Dict[str, GS2Script] = {}
        self.classes: Dict[str, GS2Script] = {}
        self.ganis: Dict[str, GS2Gani] = {}

    # -- loading -------------------------------------------------------------

    def load(self):
        """Scan weapons/ and scripts/ and compile every clientside half."""
        weapons_dir = getattr(self.server.config, 'weapons_dir', None) or 'weapons'
        self._load_dir(Path(weapons_dir), 'weapon')
        self._load_dir(self.base_path / 'scripts', 'class')

        scripts = list(self.weapons.values()) + list(self.classes.values())
        compiled = sum(1 for s in scripts if s.bytecode)
        if compiled:
            logger.info(f"GS2: {compiled} compiled script(s) "
                        f"({len(self.weapons)} weapon(s), {len(self.classes)} class(es)); "
                        f"{len(scripts) - compiled} served as GS1")
        elif not self.compiler.available:
            logger.info("GS2: no gs2test compiler and no precompiled .gs2bc; "
                        "serving GS1 scripts only")

    def _load_dir(self, directory: Path, kind: str):
        if not directory.is_dir():
            return
        for path in sorted(directory.glob("*.txt")):
            try:
                self._load_file(path, kind)
            except Exception as e:
                logger.warning(f"Failed to load {kind} script {path.name}: {e}")

    def _load_file(self, path: Path, kind: str):
        source = path.read_text(encoding='latin-1', errors='replace')
        if kind == 'weapon':
            parsed = parse_weapon_file(source)
            if parsed is None:
                return
            name, image, script_source = parsed
        else:
            name, image, script_source = path.stem, '', source

        serverside, clientside = split_clientside(script_source)
        script = GS2Script(kind=kind, name=name, image=image,
                           source=script_source, clientside=clientside,
                           source_path=path, mod_time=path.stat().st_mtime)
        config = self.server.config
        if kind == 'weapon' and serverside:
            note_gs2_server_half("weapon", name, serverside, config)
        if (kind == 'weapon' and serverside
                and not server_half_is_gs2(serverside, kind, config)):
            from .gs1_host import compile_gs1
            from .npc import NPC
            script.server_program = compile_gs1(serverside)
            if script.server_program is not None:
                script.server_runtime = NPC(0, name)
                script.server_runtime.gs1_program = script.server_program
                script.server_runtime.gs1_source = serverside
                manager = getattr(self.server, "npc_manager", None)
                if manager is not None:
                    manager.register_weapon_runtime(script.server_runtime)
        # Script.cpp:480-513 requires an NPC server (Server.cpp:973-986).
        if getattr(config, 'serverside', False):
            engine = explicit_engine(clientside, 'client', config)
            if engine != 'gs1':     # a forced GS1 half stays text
                script.bytecode = self._bytecode_for(path, clientside, name) or b''
                if not script.bytecode and (engine == 'gs2'
                                            or looks_like_gs2(clientside)):
                    script.clientside = ''
        script.build_headers(script_source)

        target = self.weapons if kind == 'weapon' else self.classes
        target[name.lower()] = script

    def _bytecode_for(self, path: Path, clientside: str, name: str) -> Optional[bytes]:
        """Compiled bytecode for a clientside half, via the on-disk cache when
        it is at least as new as the source (which is also the only input path
        when the compiler binary is missing)."""
        cache_path = path.with_suffix('.gs2bc')
        if cache_path.is_file() and cache_path.stat().st_mtime >= path.stat().st_mtime:
            return cache_path.read_bytes()

        bytecode = self.compiler.compile(clientside, name)
        if bytecode:
            try:
                cache_path.write_bytes(bytecode)
            except OSError as e:
                logger.debug(f"Could not cache bytecode for {name}: {e}")
        return bytecode

    # -- lookup --------------------------------------------------------------

    def get_weapon(self, name: str) -> Optional[GS2Script]:
        return self.weapons.get(name.lower())

    # -- level NPC client halves ---------------------------------------------

    def npc_bytecode_enabled(self) -> bool:
        """Whether level NPCs may ship compiled client scripts at all.

        Only `generation = modern` (here also: unset) sends PLO_NPCBYTECODE;
        classic and newmain never do (Level.cpp:1475, origin/beta4). The
        compile needs the NPC server, as for weapons (Script.cpp:510-511)."""
        config = self.server.config
        generation = str(getattr(config, 'generation', '') or '').strip().lower()
        return (generation in ('', 'modern')
                and bool(getattr(config, 'serverside', False)))

    def compile_npc_client(self, client_half: str,
                           who: str) -> Tuple[bytes, str]:
        """Compile an NPC's client half to GS2 bytecode: (bytecode, error).

        `(b'', '')` means the half is not GS2 or there is nothing to compile
        with (the caller keeps today's text SCRIPT); a non-empty error is a
        compiler rejection of a half that resolved to GS2 (also text SCRIPT,
        no bytecode packet; the caller reports it). Results are memoised by
        source in the compiler, so equal scripts compile once."""
        if not self.npc_bytecode_enabled() or not client_half.strip():
            return b'', ''
        source = minify(client_half)
        if not source:
            return b'', ''
        engine = explicit_engine(source, 'client', self.server.config)
        if engine is None:
            engine = 'gs2' if looks_like_gs2(source) else 'gs1'
        if engine != 'gs2':
            return b'', ''
        if not self.compiler.available:
            logger.debug("GS2: no compiler, NPC %s keeps its text script", who)
            return b'', ''
        bytecode = self.compiler.compile(source, who)
        if not bytecode:
            return b'', self.compiler.last_error or "compile failed"
        return bytecode, ''

    def script_class_changed(self, name: str):
        """A script class was added, replaced or removed: every NPC that joined
        it re-sends its props (CLASS list) and bytecode on the next tick."""
        manager = getattr(self.server, 'npc_manager', None)
        mark = getattr(manager, 'mark_class_users_dirty', None)
        if mark is not None:
            mark(name)

    @staticmethod
    def _atomic_write(path: Path, text: str):
        """Replace a source file without exposing a partially written file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.",
                                         dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="latin-1", errors="replace") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    @staticmethod
    def _encoded_weapon_filename(name: str) -> str:
        return ''.join(
            char if char.isascii() and (char.isalnum() or char == '.')
            else f"%{ord(char):03d}"
            for char in f"weapon{name}.txt"
        )

    def upsert_weapon(self, name: str, image: str, source: str) -> GS2Script:
        """Persist and load an NC-created or replaced weapon."""
        name, image = _header_value(name), _header_value(image)
        current = self.get_weapon(name)
        directory = Path(getattr(self.server.config, "weapons_dir", None)
                         or "weapons")
        path = (current.source_path if current and current.source_path
                else directory / self._encoded_weapon_filename(name))
        lines = ["GRAWP001", f"REALNAME {name}", f"IMAGE {image}"]
        if source:
            lines.extend(("SCRIPT", source, "SCRIPTEND"))
        self._atomic_write(path, '\n'.join(lines) + '\n')
        if current and current.server_runtime is not None:
            manager = getattr(self.server, "npc_manager", None)
            if manager is not None:
                manager.unregister_weapon_runtime(current.server_runtime)
        self._load_file(path, 'weapon')
        return self.get_weapon(name)  # type: ignore[return-value]

    def delete_weapon(self, name: str) -> bool:
        weapon = self.weapons.pop(name.lower(), None)
        if weapon is None:
            return False
        if weapon.server_runtime is not None:
            manager = getattr(self.server, "npc_manager", None)
            if manager is not None:
                manager.unregister_weapon_runtime(weapon.server_runtime)
        if weapon.source_path is not None:
            weapon.source_path.unlink(missing_ok=True)
            weapon.source_path.with_suffix('.gs2bc').unlink(missing_ok=True)
        return True

    def upsert_classic_weapon(self, name: str, image: str,
                              source: str) -> GS2Script:
        """Create/update a persistent classic weapon from an NPC script."""
        name, image = _header_value(name), _header_value(image)
        weapon = self.get_weapon(name)
        if weapon is not None and weapon.source == source:
            weapon.mod_time = time.time()
            return weapon

        serverside, clientside = split_clientside(source)
        weapon = GS2Script(kind="weapon", name=name, image=image,
                           source=source,
                           clientside=clientside)
        if serverside and not server_half_is_gs2(
                serverside, "weapon", self.server.config):
            from .gs1_host import compile_gs1
            from .npc import NPC
            weapon.server_program = compile_gs1(serverside)
            if weapon.server_program is not None:
                weapon.server_runtime = NPC(0, name)
                weapon.server_runtime.gs1_program = weapon.server_program
                weapon.server_runtime.gs1_source = serverside
                manager = getattr(self.server, "npc_manager", None)
                if manager is not None:
                    manager.register_weapon_runtime(weapon.server_runtime)
        weapon.build_headers(source)
        weapon.mod_time = time.time()
        self.weapons[name.lower()] = weapon
        self._save_classic_weapon(weapon, source)
        return weapon

    def _save_classic_weapon(self, weapon: GS2Script, source: str):
        directory = Path(getattr(self.server.config, "weapons_dir", None)
                         or "weapons")
        encoded = self._encoded_weapon_filename(weapon.name)
        lines = ["GRAWP001", f"REALNAME {_header_value(weapon.name)}",
                 f"IMAGE {_header_value(weapon.image)}"]
        if source:
            lines.extend(("SCRIPT", source, "SCRIPTEND"))
        try:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / encoded).write_text(
                '\n'.join(lines) + '\n', encoding='latin-1',
                errors='replace')
        except OSError as exc:
            logger.warning("Could not save weapon %s: %s", weapon.name, exc)

    def get_class(self, name: str) -> Optional[GS2Script]:
        return self.classes.get(name.lower())

    def upsert_class(self, name: str, source: str) -> GS2Script:
        """Persist and load an NC-created or replaced script class."""
        current = self.get_class(name)
        encoded = ''.join(
            char if char.isascii() and (char.isalnum() or char in '._-')
            else f"%{ord(char):03d}" for char in name)
        path = (current.source_path if current and current.source_path
                else self.base_path / 'scripts' / f'{encoded}.txt')
        self._atomic_write(path, source)
        self._load_file(path, 'class')
        self.script_class_changed(name)
        return self.get_class(name)  # type: ignore[return-value]

    def delete_class(self, name: str) -> bool:
        script = self.classes.pop(name.lower(), None)
        if script is None:
            return False
        if script.source_path is not None:
            script.source_path.unlink(missing_ok=True)
            script.source_path.with_suffix('.gs2bc').unlink(missing_ok=True)
        self.script_class_changed(name)
        return True

    def get_gani(self, name: str) -> Optional[GS2Gani]:
        """Compile a .gani's script, memoised by name.

        Loaded on demand rather than scanned at startup, the way
        ResourceManager::findOrAddResource does it - ganis are asked for by
        name and only a handful of a server's set is ever requested. Unlike
        that one we do NOT memoise misses, since the names come straight off
        the wire and a client naming files that don't exist would otherwise
        grow the table without bound.
        """
        if name.lower().endswith('.gani'):
            name = name[:-5]
        cached = self.ganis.get(name.lower())
        if cached is not None:
            return cached

        filesystem = getattr(self.server, 'filesystem', None)
        raw = filesystem.read_file(f"{name}.gani") if filesystem is not None else None
        if raw is None:
            return None

        info = parse_gani(raw.decode('latin-1', errors='replace'))
        if info is None:
            return None
        gani = GS2Gani(name=name, setbackto=info["setbackto"],
                       script=info["script"], continuous=info["continuous"])
        gani.bytecode = self.compiler.compile(gani.script, name) or b''
        gani.checksum = zlib.crc32(gani.bytecode) & 0xFFFFFFFF
        self.ganis[name.lower()] = gani
        return gani

    # -- wire ----------------------------------------------------------------

    async def send_weapon_bytecode(self, player: 'Player', name: str) -> bool:
        """Answer PLI_UPDATESCRIPT with PLO_WEAPONBYTECODE2.

        Wrapped in PLO_RAWDATA: bytecode is binary and any 0x0a byte in it
        would otherwise end the packet early (Weapon::sendByteCodeToPlayer).
        """
        script = self.get_weapon(name)
        if script is None or not script.bytecode:
            return False
        packet = build_npc_weapon_script(script.header, script.bytecode)
        await player.send_raw(build_raw_data_announcement(len(packet)) + packet)
        logger.debug(f"GS2: sent weapon {script.name} bytecode "
                     f"({len(script.bytecode)} bytes) to player {player.id}")
        return True

    async def send_class_bytecode(self, player: 'Player', name: str,
                                  checksum: int = 0):
        """Answer PLI_UPDATECLASS (PlayerClientPackets.cpp:1576-1618).

        Nothing without the NPC server. A class whose checksum the client
        already has is registered again (ScriptClass::registerWithPlayer,
        ScriptClass.cpp:72-84: modern generation only, PLO_LOADSCRIPT for
        5.07+, the bytecode itself for older clients); otherwise its bytecode
        goes out (:86-97): PLO_HEADEREDBYTECODE `{GSHORT len}{header}{code}`
        for 5.07+, PLO_CLASSBYTECODE `{GCHAR len}{name}{code}` before, both
        inside PLO_RAWDATA. A missing class gets an empty stub."""
        from .handlers.versions import client_version
        config = self.server.config
        if not getattr(config, 'serverside', True):
            return
        version = client_version(player)
        script = self.get_class(name)
        if script is None:
            if version >= 5.07:
                stub = to_csv(['class', name, '0', _ZERO_KEY, _ZERO_CRC])
                await player.send_raw(build_npc_weapon_script(stub, b''))
            else:
                packet = build_class_bytecode(name, b'')
                await player.send_raw(build_raw_data_announcement(len(packet)) + packet)
            return
        if checksum == script.checksum:
            generation = str(getattr(config, 'generation', '') or '').lower()
            if generation in ('', 'modern') and script.header_with_crc and script.bytecode:
                if version >= 5.07:
                    await player.send_raw(build_load_script_header(script.header_with_crc))
                else:
                    await self._send_class_code(player, script, version)
            return
        await self._send_class_code(player, script, version)

    async def _send_class_code(self, player: 'Player', script: 'GS2Script',
                               version: float) -> None:
        """ScriptClass::sendByteCodeToPlayer (ScriptClass.cpp:86-97)."""
        if not script.bytecode:
            return
        if version >= 5.07:
            packet = build_npc_weapon_script(script.header, script.bytecode)
        else:
            packet = build_class_bytecode(script.name, script.bytecode)
        await player.send_raw(build_raw_data_announcement(len(packet)) + packet)
        logger.debug(f"GS2: sent class {script.name} bytecode "
                     f"({len(script.bytecode)} bytes) to player {player.id}")

    def find_loaded_gani(self, name: str) -> Optional[GS2Gani]:
        """AnimationManager::findResource: a gani already loaded, without
        loading one."""
        if name.lower().endswith('.gani'):
            name = name[:-5]
        return self.ganis.get(name.lower())

    async def send_gani(self, player: 'Player', name: str, checksum: int = 0):
        """Answer PLI_UPDATEGANI (PlayerClientPackets.cpp:1532-1562). The file
        is the lower-cased name + `.gani`. A default gani, or one the server
        cannot load, gets a bare PLO_LOADGANI naming it; a known one gets its
        bytecode when the client's checksum differs, then PLO_LOADGANI with
        its SETBACKTO.

        Divergence: the reference never sends gani bytecode (GameAni::setScript
        stores the compile result in m_client_script, but sendByteCodeToPlayer
        and hasChecksum read m_script and checksums nothing sets,
        GameAni.cpp:154-175); here a compiled gani script does go out."""
        file_name = name.lower() + ".gani"
        gani = None if file_name in DEFAULT_GANIS else self.get_gani(file_name)
        if gani is None:
            await player.send_raw(build_load_gani(name, None))
            return
        if gani.bytecode and gani.checksum != checksum:
            packet = build_gani_script(gani.name, gani.bytecode)
            await player.send_raw(build_raw_data_announcement(len(packet)) + packet)
            logger.debug(f"GS2: sent gani {gani.name} bytecode "
                         f"({len(gani.bytecode)} bytes) to player {player.id}")
        await player.send_raw(build_load_gani(name, gani.setbackto))

    async def announce_weapon(self, player: 'Player', name: str) -> bool:
        """Push a compiled weapon to a player: PLO_NPCWEAPONADD carrying the
        image and joined-class list, then the PLO_LOADSCRIPT header. The client
        pulls the bytecode itself with PLI_UPDATESCRIPT. Built-in item weapons
        (bow, bomb, ...) are a bare PLO_DEFAULTWEAPON id instead."""
        from .items import DEFAULT_WEAPON_IDS
        default = DEFAULT_WEAPON_IDS.get(name)
        if default is not None and self.get_weapon(name) is None:
            await player.send_raw(build_default_weapon(int(default)))
            return True
        script = self.get_weapon(name)
        if script is None:
            return False
        if not script.bytecode:
            await player.send_raw(build_npc_weapon_add(
                script.name, script.image, script.clientside))
            return True
        await player.send_raw(build_npc_weapon_add_scripted(
            script.name, script.image, script.joined_classes))
        await player.send_raw(build_load_script_header(script.header_with_crc))
        return True

    async def announce_weapons(self, player: 'Player'):
        """Announce every compiled weapon the player already owns."""
        for name in list(getattr(player, 'weapons', []) or []):
            await self.announce_weapon(player, name)
