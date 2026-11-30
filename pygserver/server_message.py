"""
pygserver.server_message - the texts a game client is greeted with at login.

PlayerClient::sendLogin stage 0 (GServer-v2 server/src/player/PlayerClient.cpp:
521-529) sends three greeting packets between the minimap and the staff guilds:

- PLO_RPGWINDOW (clients from 2.1): `"Welcome to <name>.","<vendor> <name>
  programmed by <credits>."`, the `name` server option first, then the
  server's own identity strings (APP_VENDOR / APP_NAME / APP_CREDITS, which
  are compile-time constants of the reference build; pygserver uses its own);
- PLO_STARTMESSAGE (every client): the text of `config/servermessage.html`
  (Server::loadServerMessage, Server.cpp:877-882: `\\r` removed, `\\n` turned
  into a space; an absent file is an empty message);
- PLO_SERVERTEXT with no body (every client; "allows serverwarp and some other
  things", :528).

The message file is read from the server folder only: the name is fixed, it
must be a regular file, no symlink is followed (neither the file nor a folder
on its way below the server folder, even a link that stays inside it), and at
most MAX_MESSAGE_BYTES of it are used (the reference has no cap).
"""

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

# Bytes of servermessage.html that reach a client.
MAX_MESSAGE_BYTES = 16 * 1024

MESSAGE_FILE = Path("config") / "servermessage.html"

# pygserver's own identity in the RPG window line (the reference sends its
# build's APP_VENDOR, APP_NAME and APP_CREDITS).
VENDOR = "OpenReborn2"
PRODUCT = "pygserver"
CREDITS = "the OpenReborn2 contributors"

# The option text is one wire line: line breaks would end the packet early.
_LINE_BREAKS = str.maketrans({"\r": None, "\n": None})


def rpg_window_text(server_name: str) -> str:
    """The PLO_RPGWINDOW body (PlayerClient.cpp:523)."""
    name = str(server_name or "").translate(_LINE_BREAKS)
    return (f'"Welcome to {name}.","{VENDOR} {PRODUCT} programmed by {CREDITS}."')


def read_server_message(base_dir) -> str:
    """The server message for `base_dir`: the capped, single-line content of
    `<base_dir>/config/servermessage.html`, or "" when it is absent, not a
    regular file, reached through a symlink, or unreadable."""
    try:
        path = Path(os.path.realpath(base_dir or "."))
        for part in MESSAGE_FILE.parts:
            path = path / part
            if path.is_symlink():
                return ""
        if not path.is_file():
            return ""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            data = handle.read(MAX_MESSAGE_BYTES)
    except (OSError, ValueError):
        return ""
    text = data.decode("latin-1").replace("\r", "").replace("\n", " ")
    return text


def server_message_for(server) -> str:
    """The message for a server object, re-read on each login so an edit
    through RC (config/servermessage.html) shows at once."""
    config = getattr(server, "config", None)
    return read_server_message(getattr(config, "base_dir", None))
