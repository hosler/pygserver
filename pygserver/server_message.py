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

import errno
import logging
import os
import stat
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


_warned = False


def _refuse(why: str) -> str:
    """One warning per process, so an operator whose `config/` is a symlink learns why the greeting
    is empty without a line at every login."""
    global _warned
    if not _warned:
        _warned = True
        logger.warning("config/servermessage.html is not used: %s", why)
    return ""


def read_server_message(base_dir) -> str:
    """The server message for `base_dir`: the capped, single-line content of
    `<base_dir>/config/servermessage.html`, or "" when it is absent, not a
    regular file, reached through a symlink, or unreadable.

    The config folder is opened O_DIRECTORY | O_NOFOLLOW and the file relative to that descriptor
    with O_NOFOLLOW | O_NONBLOCK, then checked with fstat: there is no gap between a check and the
    open for a swap to use, and a FIFO swapped in cannot block the event loop."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        folder = os.open(Path(os.path.realpath(base_dir or ".")) / MESSAGE_FILE.parent,
                         os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return _refuse("the config folder is a symlink or not a folder (%s)" % exc.strerror) \
            if exc.errno in (errno.ELOOP, errno.ENOTDIR) else ""
    except ValueError:
        return ""
    try:
        try:
            descriptor = os.open(MESSAGE_FILE.name, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0),
                                 dir_fd=folder)
        except FileNotFoundError:
            return ""
        except OSError as exc:
            return _refuse("it is a symlink") if exc.errno == errno.ELOOP else ""
        finally:
            os.close(folder)
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return _refuse("it is not a regular file")
            data = handle.read(MAX_MESSAGE_BYTES + 1)
    except OSError:
        return ""
    if len(data) > MAX_MESSAGE_BYTES:
        data = data[:MAX_MESSAGE_BYTES]
        _refuse("it is longer than %d bytes and was cut" % MAX_MESSAGE_BYTES)
    return data.decode("latin-1").replace("\r", "").replace("\n", " ")


def server_message_for(server) -> str:
    """The message for a server object, re-read on each login so an edit
    through RC (config/servermessage.html) shows at once."""
    config = getattr(server, "config", None)
    return read_server_message(getattr(config, "base_dir", None))
