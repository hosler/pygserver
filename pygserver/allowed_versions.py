"""
pygserver.allowed_versions - which game-client builds may log in.

The reference reads `config/allowedversions.txt` (Server::loadAllowedVersions,
GServer-v2 server/src/Server.cpp:686-752) and checks every game-client login
against it right after the login packet is parsed (PlayerClient::handleLogin,
PlayerClient.cpp:389-422). RC and NC logins are never checked.

Two file formats:
- `[generation-range]` anywhere in the file: the line naming the server's
  `generation` (classic / newmain / modern) holds a comma list.
- otherwise every non-empty line is one entry.
An entry is a token (exact version id match) or `first:last` (an inclusive
range of version ids). Comments (`//`, `/* */`), tabs, spaces and CRs are
stripped before parsing, as removeComments and the removeAllI calls do.

The file is re-read when it changes (the reference reloads it on a file
event, Server.Init.cpp:214, and every five minutes, :188).

Divergence: a server folder without the file admits every build, as
pygserver always has. The reference would admit nobody (an empty list
matches no version), and its shipped default file
(bin/servers/default/config/allowedversions.txt:3-5) narrows each
generation to one era; a folder that wants either puts the file in place.
"""

import logging
import os
from pathlib import Path
from typing import List, Optional, Tuple

from .handlers.versions import CLIENT_VERSION_TOKEN_ROWS, version_id

logger = logging.getLogger(__name__)

# ServerGenerationNames (Server.h:108-112).
GENERATION_NAMES = ("classic", "newmain", "modern")

# Bound on how much of the file is read; the shipped one is under 2 KiB.
MAX_FILE_BYTES = 256 * 1024


def remove_comments(text: str) -> str:
    """removeComments (gs2lib IUtil.cpp:338-370) with newLine "\\n": `//` to
    the end of the line (not after a ':' and not `//#CLIENTSIDE`), then
    `/* ... */`. An unterminated `//` runs to the end of the text; an
    unterminated `/*` loses one character (removeI(pos, -1 + 2))."""
    out = text
    pos = -1
    while True:
        pos = out.find("//", pos + 1)
        if pos == -1:
            break
        if pos > 0 and out[pos - 1] == ':':
            continue
        if out[pos:pos + 13] == "//#CLIENTSIDE":
            continue
        end = out.find("\n", pos)
        out = out[:pos] + ("" if end == -1 else out[end:])
    pos = -1
    while True:
        pos = out.find("/*", pos + 1)
        if pos == -1:
            break
        end = out.find("*/", pos)
        out = out[:pos] + (out[pos + 1:] if end == -1 else out[end + 2:])
    return out


def server_generation(config) -> str:
    """The `generation` option. pygserver treats an unset one as `modern`,
    as the rest of pygserver does (README `generation`), where the
    reference's own cache default is `classic` (Server.h:512)."""
    value = str(getattr(config, 'generation', '') or '').strip().lower()
    return value if value in GENERATION_NAMES else "modern"


def version_string(token: str) -> str:
    """getVersionString(token, PLTYPE_ANYCLIENT) (gs2lib IUtil.cpp:271-286):
    it indexes clientVersions[], the token table, so it hands back the token
    itself ("" for an unknown one), not the display name. The disconnect
    text therefore reads e.g. "Allowed: G3D14097 - G3D0511C"."""
    return CLIENT_VERSION_TOKEN_ROWS[version_id(token)]


def parse_allowed_versions(text: str, generation: str) -> Tuple[List[str], str]:
    """(entries, display string) the way loadAllowedVersions builds
    m_allowedVersions and m_allowedVersionString (Server.cpp:686-752)."""
    versions = remove_comments(text)
    for ch in ("\r", "\t", " "):
        versions = versions.replace(ch, "")
    entries: List[str] = []
    shown: List[str] = []
    if "[generation-range]" in versions:
        line = versions.find(generation)
        if line != -1:
            sep = versions.find("=", line)
            if sep != -1:
                end = versions.find("\n", sep + 1)
                value = versions[sep + 1:] if end == -1 else versions[sep + 1:end]
                # string::split(..., ",") drops empty tokens
                # (StringUtils.h:783-787); so does splitToVector for ':'.
                for entry in (e for e in value.strip().split(",") if e):
                    entries.append(entry)
                    parts = [p for p in entry.split(":") if p]
                    if len(parts) == 1:
                        shown.append(version_string(parts[0]))
                    elif len(parts) == 2:
                        if version_id(parts[0]) != 0 and version_id(parts[1]) != 0:
                            shown.append(f"{version_string(parts[0])} - "
                                         f"{version_string(parts[1])}")
        if not entries:
            logger.error("Could not find generation range for '%s' in "
                         "allowedversions.txt.", generation)
        return entries, ", ".join(shown)
    # Old format (Server.cpp:734-751): CString::tokenize (strtok) drops
    # empty lines.
    entries = [line for line in versions.split("\n") if line]
    for entry in entries:
        loc = entry.find(":")
        if loc == -1:
            shown.append(version_string(entry))
        else:
            shown.append(f"{version_string(entry[:loc])} - "
                         f"{version_string(entry[loc + 1:])}")
    return entries, ", ".join(shown)


def version_allowed(entries: List[str], client_version_id: int) -> bool:
    """The check in PlayerClient::handleLogin (PlayerClient.cpp:390-414).
    Ranges compare ids, so one only takes CLVER_UNKNOWN (0) when its first
    token is unknown too; a single entry matches by id."""
    for entry in entries:
        if ":" in entry:
            # readString(":") then readString(""): the rest of the entry.
            first, _, rest = entry.partition(":")
            low, high = version_id(first.strip()), version_id(rest.strip())
            if low <= client_version_id <= high:
                return True
        elif client_version_id == version_id(entry):
            return True
    return False


class AllowedVersions:
    """The parsed list for one server folder, re-read when the file changes.
    `entries` is None while no file is present (every build admitted)."""

    def __init__(self, path: Optional[Path], generation: str):
        self.path = path
        self.generation = generation
        self._stamp: Optional[Tuple[int, int]] = None
        self.entries: Optional[List[str]] = None
        self.display = ""
        self._loaded = False

    @classmethod
    def from_text(cls, text: str, generation: str = "modern") -> 'AllowedVersions':
        allowed = cls(None, generation)
        allowed.entries, allowed.display = parse_allowed_versions(text, generation)
        allowed._loaded = True
        return allowed

    def _current_stamp(self) -> Optional[Tuple[int, int]]:
        if self.path is None:
            return None
        try:
            stat = os.stat(self.path)
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def refresh(self) -> None:
        if self.path is None:
            return
        stamp = self._current_stamp()
        if self._loaded and stamp == self._stamp:
            return
        self._stamp = stamp
        self._loaded = True
        if stamp is None:
            self.entries, self.display = None, ""
            # Kept permissive on purpose; the reference refuses every game
            # client when the file is missing (Server.cpp:686-752).
            logger.warning(
                "%s is missing: every client version is admitted. The "
                "reference server refuses all game clients in this case.",
                self.path)
            return
        try:
            with open(self.path, 'rb') as f:
                text = f.read(MAX_FILE_BYTES).decode('latin-1')
        except OSError as e:
            logger.warning("allowedversions.txt unreadable (%s); admitting "
                           "every client build", e)
            self.entries, self.display = None, ""
            return
        self.entries, self.display = parse_allowed_versions(text, self.generation)

    def allows(self, client_version_id: int) -> bool:
        self.refresh()
        if self.entries is None:
            return True
        return version_allowed(self.entries, client_version_id)

    def disconnect_message(self) -> str:
        """PlayerClient.cpp:416-419."""
        self.refresh()
        return ("Your client version is not allowed on this server.\rAllowed: "
                + self.display)


def allowed_versions_for(server) -> AllowedVersions:
    """The server's list, created on first use from
    `<base_dir>/config/allowedversions.txt` (the folder the other config
    files are read from)."""
    allowed = getattr(server, 'allowed_versions', None)
    if isinstance(allowed, AllowedVersions):
        return allowed
    config = getattr(server, 'config', None)
    base = getattr(config, 'base_dir', None) or "."
    allowed = AllowedVersions(Path(base) / "config" / "allowedversions.txt",
                              server_generation(config))
    try:
        server.allowed_versions = allowed
    except AttributeError:
        pass
    return allowed


__all__ = [
    "AllowedVersions", "allowed_versions_for", "parse_allowed_versions",
    "remove_comments", "server_generation", "version_allowed",
    "version_string",
]
