"""GS1 `copylevel` / `deletelevel` and links to missing levels.

Reference, origin/beta4: fn_copylevel (GS1Commands.cpp:1062-1074) copies the
level file found case-insensitively (FileSystem::infoi) beside itself under
the new name, overwriting; fn_deletelevel (:1107-1123) warps the level's
players to the safe place (Server.cpp:1749-1770) and removes the file; the
file watcher then reloads a replaced level or forgets a deleted one
(Server.Init.cpp:436-448). Both loaders drop a link whose destination is not a
level file (LevelLoader.cpp:629-630, :845-846).

The name confinement is pygserver's own (the reference has none): every
refusal below must leave the whole tree, inside and outside the level
folder, byte for byte as it was.
"""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pygserver.level import Level
from pygserver.world import World

from .test_level_binary import board, build
from .test_level_entry_cache import loaded_player, make_server


def level_bytes(tile):
    level = Level("x.nw")
    level.set_tile(5, 5, tile)
    return level.serialize().encode("latin-1")


def snapshot(root):
    """Every entry under `root`: kind, link target and file bytes."""
    seen = {}
    for here, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(here, name)
            if os.path.islink(path):
                seen[path] = ("link", os.readlink(path))
            elif os.path.isdir(path):
                seen[path] = ("dir", None)
            else:
                with open(path, "rb") as handle:
                    seen[path] = ("file", handle.read())
    return seen


@pytest.fixture
def world(tmp_path):
    """tmp/world is the level folder; tmp/outside must never change."""
    levels = tmp_path / "world"
    (levels / "sub").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.nw").write_bytes(b"GLEVNW01\nSECRET\n")
    (outside / "keep.txt").write_bytes(b"keep")
    (levels / "a.nw").write_bytes(level_bytes(11))
    (levels / "b.nw").write_bytes(level_bytes(22))
    (levels / "onlinestartlocal.nw").write_bytes(level_bytes(33))
    (levels / "sub" / "deep.nw").write_bytes(level_bytes(44))
    (levels / "notes.txt").write_bytes(b"notes")
    (levels / "dir.nw").mkdir()
    (levels / "evil.nw").symlink_to(outside / "secret.nw")
    (levels / "escape").symlink_to(outside, target_is_directory=True)
    server = make_server(tmp_path, levels_dir=str(levels))
    return server, levels, outside


def run_gs1(server, level, code, spins=40):
    from pygserver.gs1_host import compile_gs1, run_npc_event
    from pygserver.npc import NPC

    async def main():
        npc = NPC(1, "t")
        npc.level = level
        npc.gs1_program = compile_gs1(code)
        run_npc_event(npc, "created", server, None)
        for _ in range(spins):
            await asyncio.sleep(0)
    asyncio.run(main())


def gs1(server, code):
    """Command arguments are raw text in GS1 (no quotes)."""
    level = server.world.get_level("a.nw")
    run_gs1(server, level, "if (created) { " + code + " }")


# -- copylevel ---------------------------------------------------------------------

def test_copylevel_copies_beside_the_source(world):
    server, levels, outside = world
    gs1(server, 'copylevel a.nw,c.nw;')
    assert (levels / "c.nw").read_bytes() == (levels / "a.nw").read_bytes()
    assert server.world.get_level("c.nw").get_tile(5, 5) == 11


def test_copylevel_lands_in_the_source_folder(world):
    server, levels, outside = world
    gs1(server, 'copylevel deep.nw,deep2.nw;')
    assert (levels / "sub" / "deep2.nw").read_bytes() == level_bytes(44)
    assert not (levels / "deep2.nw").exists()


def test_copylevel_finds_the_source_case_insensitively(world):
    server, levels, outside = world
    gs1(server, 'copylevel A.NW,c.nw;')
    assert (levels / "c.nw").read_bytes() == level_bytes(11)


def test_copylevel_overwrites_and_reloads_the_cached_level(world):
    """The watcher reloads a replaced level and sends it again to its
    players (Server.Init.cpp:443-448)."""
    server, levels, outside = world
    target = server.world.get_level("b.nw")
    player = loaded_player(server)
    asyncio.run(player.warp("b.nw", 30, 30))
    assert target.get_tile(5, 5) == 22
    gs1(server, 'copylevel a.nw,b.nw;')
    assert (levels / "b.nw").read_bytes() == level_bytes(11)
    assert target.get_tile(5, 5) == 11
    assert player.level is target


def test_copylevel_copies_the_file_not_the_memory(world):
    server, levels, outside = world
    server.world.get_level("a.nw")._tiles[0] = 99
    gs1(server, 'copylevel a.nw,c.nw;')
    assert (levels / "c.nw").read_bytes() == level_bytes(11)


def test_copylevel_of_a_missing_level_does_nothing(world):
    server, levels, outside = world
    before = snapshot(levels.parent)
    gs1(server, 'copylevel nothere.nw,c.nw;')
    assert snapshot(levels.parent) == before


@pytest.mark.parametrize("command,args", [
    ("copylevel", ["a.nw"]), ("copylevel", ["a.nw", "c.nw", "d.nw"]),
    ("deletelevel", []), ("deletelevel", ["a.nw", "b.nw"])])
def test_a_wrong_argument_count_does_nothing(world, command, args):
    """The reference throws on any other count (GS1Commands.cpp:1064-1065,
    :1109-1110). Called directly: how the text splits into arguments is the
    GS1 parser's business."""
    from pygserver.gs1.commands import _COMMANDS
    server, levels, outside = world
    before = snapshot(levels.parent)
    _COMMANDS[command](SimpleNamespace(server=server), args, None, None, None)
    assert snapshot(levels.parent) == before


# One refusal per confinement rule. Each must leave the whole tree unchanged.
REFUSED_TARGETS = {
    "separator": "sub/x.nw",
    "backslash": "sub\\x.nw",
    "dotdot": "../outside/x.nw",
    "dotdot_bare": "..x.nw",
    "absolute": "@OUTSIDE@/x.nw",
    "leading_dot": ".x.nw",
    "no_suffix": "x",
    "other_suffix": "x.txt",
    "gmap_suffix": "x.gmap",
    "symlink_target": "evil.nw",
    "directory_target": "dir.nw",
    "empty": "",
}


@pytest.mark.parametrize("rule", sorted(REFUSED_TARGETS))
def test_copylevel_refuses_unconfined_targets(world, rule):
    server, levels, outside = world
    name = REFUSED_TARGETS[rule].replace("@OUTSIDE@", str(outside))
    before = snapshot(levels.parent)
    gs1(server, f'copylevel a.nw,{name};')
    assert snapshot(levels.parent) == before
    assert (outside / "secret.nw").read_bytes() == b"GLEVNW01\nSECRET\n"


def test_copylevel_refuses_a_nul_in_the_name(world):
    server, levels, outside = world
    before = snapshot(levels.parent)
    assert server.world.copy_level_file("a.nw", "x\x00.nw") is None
    assert server.world.copy_level_file("a.nw", "x\n.nw") is None
    assert snapshot(levels.parent) == before


def test_copylevel_refuses_a_source_that_resolves_outside(world):
    """evil.nw is indexed as a level but links out of the level folder."""
    server, levels, outside = world
    before = snapshot(levels.parent)
    gs1(server, 'copylevel evil.nw,c.nw;')
    assert snapshot(levels.parent) == before


def test_copylevel_refuses_a_target_through_a_folder_link(world):
    """A source reached through a symlinked folder is never indexed, and a
    target path through one has a separator."""
    server, levels, outside = world
    (outside / "far.nw").write_bytes(level_bytes(55))
    before = snapshot(levels.parent)
    gs1(server, 'copylevel far.nw,c.nw;')
    gs1(server, 'copylevel a.nw,escape/c.nw;')
    assert snapshot(levels.parent) == before


def test_copylevel_onto_itself_changes_nothing(world):
    server, levels, outside = world
    before = snapshot(levels.parent)
    gs1(server, 'copylevel a.nw,a.nw;')
    assert snapshot(levels.parent) == before


# -- deletelevel -------------------------------------------------------------------

def test_deletelevel_removes_the_file_and_moves_the_players(world):
    server, levels, outside = world
    level = server.world.get_level("b.nw")
    player = loaded_player(server)
    asyncio.run(player.warp("b.nw", 30, 30))
    gs1(server, 'deletelevel b.nw;')
    assert not (levels / "b.nw").exists()
    # Server::warpPlayerToSafePlace: unstickmelevel at unstickmex/y
    # (Server.h:120-121 defaults).
    assert player.level.name == "onlinestartlocal.nw"
    assert (player.x, player.y) == (30.0, 30.5)
    assert player.id not in level.get_player_ids()
    assert server.world.get_level("b.nw") is None
    assert all(cached is not level for cached in server.world.get_all_levels())


def test_deletelevel_finds_the_level_case_insensitively(world):
    server, levels, outside = world
    gs1(server, 'deletelevel B.NW;')
    assert not (levels / "b.nw").exists()


def test_deletelevel_of_an_unloaded_level_removes_the_file(world):
    server, levels, outside = world
    gs1(server, 'deletelevel deep.nw;')
    assert not (levels / "sub" / "deep.nw").exists()


def test_deletelevel_without_a_safe_level_disconnects(world):
    server, levels, outside = world
    server.config.start_level = "b.nw"   # the level being deleted is never safe
    (levels / "onlinestartlocal.nw").unlink()
    player = loaded_player(server)
    asyncio.run(player.warp("b.nw", 30, 30))
    player.disconnect = AsyncMock()
    gs1(server, 'deletelevel b.nw;')
    player.disconnect.assert_awaited_once_with("Could not warp the player to a safe level.")


def test_deletelevel_then_copylevel_in_one_script(world):
    """The file goes synchronously, so a later command sees it gone."""
    server, levels, outside = world
    gs1(server, 'deletelevel b.nw; copylevel a.nw,b.nw;')
    assert (levels / "b.nw").read_bytes() == level_bytes(11)
    assert server.world.get_level("b.nw").get_tile(5, 5) == 11


REFUSED_DELETES = {
    "separator": "sub/deep.nw",
    "dotdot": "../outside/secret.nw",
    "absolute": "@OUTSIDE@/secret.nw",
    "leading_dot": ".b.nw",
    "no_suffix": "notes",
    "other_suffix": "notes.txt",
    "symlink": "evil.nw",
    "directory": "dir.nw",
    "missing": "nothere.nw",
    "empty": "",
}


@pytest.mark.parametrize("rule", sorted(REFUSED_DELETES))
def test_deletelevel_refuses_unconfined_names(world, rule):
    server, levels, outside = world
    name = REFUSED_DELETES[rule].replace("@OUTSIDE@", str(outside))
    before = snapshot(levels.parent)
    gs1(server, f'deletelevel {name};')
    assert server.world.delete_level_file(name) is None
    assert snapshot(levels.parent) == before


def test_deletelevel_refuses_a_nul_in_the_name(world):
    server, levels, outside = world
    before = snapshot(levels.parent)
    assert server.world.delete_level_file("b\x00.nw") is None
    assert snapshot(levels.parent) == before


# -- links to missing levels -------------------------------------------------------

LINKS = [
    ("b.nw", True),           # exists
    ("sub.nw", False),        # missing
    ("B.nw", False),          # the reference matches the name exactly
    ("deep.nw", True),        # in a subfolder
    ("chicken.gmap", True),   # gmaps are in the level category
    ("b", False),             # no suffix is added
    ("#L", False),            # no form is exempt
]


def text_level(links):
    lines = ["GLEVNW01"] + [f"LINK {dest} 1 2 3 4 5 6" for dest, _ in links]
    return ("\n".join(lines) + "\n").encode("latin-1")


def kept(links):
    return [dest for dest, keep in links if keep]


def test_text_level_drops_links_to_missing_levels(world):
    server, levels, outside = world
    (levels / "chicken.gmap").write_text("GRMAP001\n")
    (levels / "links.nw").write_bytes(text_level(LINKS))
    level = server.world.get_level("links.nw")
    assert [link["dest_level"] for link in level.get_links()] == kept(LINKS)


def test_binary_level_drops_links_to_missing_levels(world):
    server, levels, outside = world
    (levels / "chicken.gmap").write_text("GRMAP001\n")
    data = build(b"GR-V1.03", board(lambda i: 1), bits=13,
                 links=[f"{dest} 1 2 3 4 5 6" for dest, _ in LINKS])
    (levels / "links.zelda").write_bytes(data)
    level = server.world.get_level("links.zelda")
    assert [link["dest_level"] for link in level.get_links()] == kept(LINKS)


def test_start_up_load_drops_links_when_the_level_joins_the_world(world):
    """The server loads level files itself and adds them (server.py); the
    check runs then, once."""
    server, levels, outside = world
    (levels / "chicken.gmap").write_text("GRMAP001\n")
    (levels / "links.nw").write_bytes(text_level(LINKS))
    level = Level.load(str(levels / "links.nw"))
    assert len(level.get_links()) == len(LINKS)
    server.world.add_level(level)
    assert [link["dest_level"] for link in level.get_links()] == kept(LINKS)


def test_a_level_from_elsewhere_keeps_its_links(world, tmp_path):
    server, levels, outside = world
    (outside / "links.nw").write_bytes(text_level(LINKS))
    level = Level.load(str(outside / "links.nw"))
    server.world.add_level(level)
    assert len(level.get_links()) == len(LINKS)


def test_reload_drops_links_to_missing_levels(world):
    server, levels, outside = world
    (levels / "links.nw").write_bytes(text_level([("b.nw", True)]))
    level = server.world.get_level("links.nw")
    assert len(level.get_links()) == 1
    (levels / "b.nw").unlink()
    server.world._level_manager.level_paths(refresh=True)
    asyncio.run(server.world.reload_level("links.nw"))
    assert level.get_links() == []


def test_a_level_deleted_by_hand_does_not_load_blank(world):
    server, levels, outside = world
    server.world._level_manager.level_paths()
    (levels / "b.nw").unlink()
    assert server.world.get_level("b.nw") is None


def test_deletelevel_of_a_gmap_segment_keeps_it_in_memory(world):
    """On a gmap the players are on the gmap level, not the segment's stub,
    so the reference warps nobody and its gmap keeps the sub-level; only the
    file goes."""
    from pygserver.world import GMap
    server, levels, outside = world
    gmap = GMap("chicken")
    gmap.width = gmap.height = 1
    gmap.grid[(0, 0)] = "b.nw"
    server.world.add_gmap(gmap)
    level = server.world.get_level("b.nw")
    player = loaded_player(server)
    asyncio.run(player.warp("b.nw", 30, 30))
    gs1(server, "deletelevel b.nw;")
    assert not (levels / "b.nw").exists()
    assert player.level is level
    assert level in server.world.get_all_levels()
