"""One start-up warning names the 3D world's files that no public folder can serve."""
import logging
import os
from types import SimpleNamespace

import pytest

pytest.importorskip("reborn_protocol.link3d")

from pygserver.filesystem import FileSystem  # noqa: E402
from pygserver.world3d import warn_missing_assets  # noqa: E402
from pygserver.world3d.config3d import load_world3d  # noqa: E402

from .test_server_options_1111 import make_server  # noqa: E402

TEMPLATE = os.path.join(os.path.dirname(__file__), "..")


def _server(root):
    server = make_server(staff=())
    server.enable3d = True
    definition = load_world3d(os.path.join(TEMPLATE, "config", "world3d.json"))
    server.world3d = SimpleNamespace(definition=definition)
    server.filesystem = FileSystem(server, str(root))
    return server, definition.scene


def test_a_server_dir_without_assets3d_logs_one_warning_with_the_command(tmp_path, caplog):
    (tmp_path / "world").mkdir()
    server, scene = _server(tmp_path)
    with caplog.at_level(logging.WARNING, logger="pygserver.world3d"):
        warn_missing_assets(server, scene)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    text = warnings[0].getMessage()
    assert "grass" in text and "more)" in text                       # listed, and capped
    assert "python -m pygserver.world3d.tools gen-assets %s" % (tmp_path / "assets3d") in text


def test_a_server_dir_with_the_generated_assets_logs_nothing(tmp_path, caplog):
    import subprocess
    import sys
    (tmp_path / "world").mkdir()
    subprocess.run([sys.executable, "-m", "pygserver.world3d.tools", "gen-assets", str(tmp_path / "assets3d")],
                   check=True, cwd=os.path.join(TEMPLATE), capture_output=True, timeout=120)
    server, scene = _server(tmp_path)
    with caplog.at_level(logging.WARNING, logger="pygserver.world3d"):
        warn_missing_assets(server, scene)
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
