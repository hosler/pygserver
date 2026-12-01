"""The server message file is opened without a check-then-open gap, and a refusal is logged once."""
import logging
import os
import signal

import pytest

from pygserver import server_message
from pygserver.server_message import read_server_message


@pytest.fixture(autouse=True)
def fresh_warning(monkeypatch):
    monkeypatch.setattr(server_message, "_warned", False, raising=False)


def _refusals(caplog):
    return [r for r in caplog.records
            if r.name == server_message.logger.name and r.levelno == logging.WARNING]


def test_a_fifo_in_place_of_the_file_does_not_block(tmp_path):
    (tmp_path / "config").mkdir()
    os.mkfifo(tmp_path / "config" / "servermessage.html")

    def stuck(signum, frame):
        raise AssertionError("read_server_message blocked on a FIFO")

    old = signal.signal(signal.SIGALRM, stuck)
    signal.alarm(5)
    try:
        assert read_server_message(tmp_path) == ""
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_the_open_goes_through_a_directory_descriptor_with_no_follow(tmp_path, monkeypatch):
    """The config folder is opened O_DIRECTORY | O_NOFOLLOW and the file relative to it, O_NONBLOCK."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "servermessage.html").write_text("hello")
    calls = []
    real = os.open

    def spy(path, flags, *args, **kw):
        calls.append((str(path), flags, kw.get("dir_fd")))
        return real(path, flags, *args, **kw)

    monkeypatch.setattr(server_message.os, "open", spy)
    assert read_server_message(tmp_path) == "hello"
    folder = [c for c in calls if c[1] & os.O_DIRECTORY]
    assert folder and folder[0][1] & os.O_NOFOLLOW
    named = [c for c in calls if c[2] is not None]
    assert named and named[0][1] & os.O_NOFOLLOW and named[0][1] & os.O_NONBLOCK


def test_a_refused_symlink_is_logged_once_per_process(tmp_path, caplog):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "servermessage.html").write_text("SECRET")
    (tmp_path / "config").symlink_to("real")
    with caplog.at_level(logging.WARNING, logger=server_message.logger.name):
        assert read_server_message(tmp_path) == ""
        assert read_server_message(tmp_path) == ""
    assert len(_refusals(caplog)) == 1
    assert "servermessage.html" in _refusals(caplog)[0].getMessage()


def test_a_fifo_refusal_is_logged_and_an_absent_file_is_not(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger=server_message.logger.name):
        assert read_server_message(tmp_path) == ""
        assert _refusals(caplog) == []
        (tmp_path / "config").mkdir()
        os.mkfifo(tmp_path / "config" / "servermessage.html")
        assert read_server_message(tmp_path) == ""
    assert len(_refusals(caplog)) == 1
