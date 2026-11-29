"""The template's ``assets3d/`` folder is public only while the 3D side runs."""
import shutil
from pathlib import Path

import pytest

pytest.importorskip("reborn_protocol.link3d")

from pygserver.filesystem import FileSystem  # noqa: E402

from .test_server_options_1111 import make_server  # noqa: E402
from .test_world3d_tcp import GOLDEN_FILE_FAILED, _want, with_3d  # noqa: E402

TEMPLATE = Path(__file__).resolve().parent.parent


@pytest.fixture
def root(tmp_path):
    (tmp_path / "world").mkdir()
    (tmp_path / "assets3d").mkdir()
    (tmp_path / "assets3d" / "grass.png").write_bytes(b"GRASSPNG")
    (tmp_path / "assets3d" / "Tower.3DS").write_bytes(b"TOWERDATA")
    return tmp_path


def test_assets3d_files_are_served_with_3d_on(root):
    server = with_3d(make_server(staff=()))
    assert b"GRASSPNG" in _want(server, root, "grass")              # the bare texture stem
    assert b"GRASSPNG" in _want(server, root, "grass.png")
    assert b"TOWERDATA" in _want(server, root, "tower.3ds")         # a shape by name, any case
    fs = FileSystem(server, str(root))
    assert (root / "assets3d") in fs.public_dirs()


def test_assets3d_is_not_a_public_folder_with_3d_off(root):
    for server in (make_server(staff=()), with_3d(make_server(staff=()), on=False)):
        assert _want(server, root, "grass") == GOLDEN_FILE_FAILED["grass"]
        assert b"TOWERDATA" not in _want(server, root, "tower.3ds")
        assert (root / "assets3d") not in FileSystem(server, str(root)).public_dirs()


def test_assets3d_adds_no_way_to_private_files_or_out_of_the_server_folder(root, tmp_path):
    (root / "accounts").mkdir()
    (root / "accounts" / "secret.png").write_bytes(b"SECRET")
    (root / "config").mkdir()
    (root / "config" / "serveroptions.png").write_bytes(b"OPTIONS")
    outside = tmp_path.parent / (tmp_path.name + "_outside.png")
    outside.write_bytes(b"OUTSIDE")
    (root / "assets3d" / "evil.png").symlink_to(outside)
    server = with_3d(make_server(staff=()))
    for name in ("secret", "accounts/secret.png", "../config/serveroptions.png", "serveroptions", "evil", "evil.png",
                 "assets3d", "../" + outside.name):
        out = _want(server, root, name)
        assert not any(x in out for x in (b"SECRET", b"OPTIONS", b"OUTSIDE")), name


def test_every_file_of_the_shipped_template_is_served_when_3d_is_on(tmp_path):
    # A copy: FileSystem creates images/, sounds/ and world/ in its server directory.
    shutil.copytree(TEMPLATE / "assets3d", tmp_path / "assets3d")
    server = with_3d(make_server(staff=()))
    files = sorted(p for p in (tmp_path / "assets3d").iterdir() if p.is_file())
    assert len(files) >= 20
    for p in files:
        assert p.read_bytes()[:64] in _want(server, tmp_path, p.name), p.name
        if p.suffix == ".png":
            assert p.read_bytes()[:64] in _want(server, tmp_path, p.stem), p.stem
    off = make_server(staff=())
    for p in files[:3]:
        assert p.read_bytes()[:64] not in _want(off, tmp_path, p.name)
