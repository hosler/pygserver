"""Scene objects are ghosted nearest the player first, paced to the link's own packet budget, and a
player's update is not queued behind the rest of the world (world3d/world3d.py ``_feed``)."""
import json
import math
import random

import pytest

link3d = pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import GhostCreated, GhostUpdated  # noqa: E402

from pygserver.world3d import world3d as w3d  # noqa: E402
from pygserver.world3d.config3d import parse_world3d  # noqa: E402

from .test_world3d import A1, A2, Pump, _ready, make_world  # noqa: E402


def world_with(count, seed=4, spread=120.0, line=False):
    rng = random.Random(seed)
    objects = []
    for i in range(count):
        x = (-spread + 2 * spread * i / max(count - 1, 1)) if line else rng.uniform(-spread, spread)
        y = 0.0 if line else rng.uniform(-spread, spread)
        objects.append({"name": "O%03d" % i, "position": [round(x, 2), round(y, 2), 1], "shape": "crate.3ds"})
    return parse_world3d(json.dumps({"sun": {}, "sky": {}, "objects": objects, "spawn": [0, 0, 1]}))


def created_objects(pump, addr):
    return [e.state.name for e in pump.events[addr] if isinstance(e, GhostCreated) and e.class_name == "GameObject"
            and e.state.name.startswith("O")]


async def test_scene_objects_arrive_nearest_the_player_first():
    d = world_with(80)
    clock, server, world, ep, tr = make_world(d)
    pump = Pump(clock, ep, tr)
    server.login(world, 1, "alice")
    pump.add(A1, "alice")
    await pump.run(30, until=lambda: len(created_objects(pump, A1)) == 80)
    order = created_objects(pump, A1)
    assert len(order) == 80
    where = {o.name: o.position for o in d.scene.objects}
    dist = [math.dist(where[n], (0.0, 0.0, 1.0)) for n in order]
    assert dist == sorted(dist)


async def test_only_a_few_objects_are_ghosted_at_a_time_and_the_rest_waits_in_the_queue():
    d = world_with(80)
    clock, server, world, ep, tr = make_world(d)
    pump = Pump(clock, ep, tr)
    alice = server.login(world, 1, "alice")
    pump.add(A1, "alice")
    await pump.run(0.2)                                              # early: the link's pace follows the client's ask
    session = world.sessions[alice.id]
    assert len(session.queue) > 40                                   # not all 80 at once
    waiting = []
    for _ in range(400):
        await pump.step()
        waiting.append(session.link.ghost_creates_waiting)   # public ServerLink API
        if not session.queue:
            break
    assert not session.queue
    assert max(waiting) <= w3d.FEED_ALONE + 5                        # the link never holds a backlog of creates
    await pump.run(5, until=lambda: len(created_objects(pump, A1)) == 80)
    assert len(created_objects(pump, A1)) == 80


async def test_the_feed_reads_the_links_public_queue_depth_only():
    """Guard: the feed uses ServerLink.ghost_creates_waiting / ghost_updates_waiting, never the ghost manager."""
    d = world_with(10)
    clock, server, world, ep, tr = make_world(d)
    pump = Pump(clock, ep, tr)
    alice = server.login(world, 1, "alice")
    pump.add(A1, "alice")
    await pump.run(0.3)
    link = world.sessions[alice.id].link
    assert isinstance(type(link).ghost_creates_waiting, property) and isinstance(type(link).ghost_updates_waiting, property)
    assert w3d._creates_waiting(link) == link.ghost_creates_waiting
    assert w3d._updates_waiting(link) == link.ghost_updates_waiting
    import inspect
    src = inspect.getsource(w3d)
    assert "_ghosts" not in src, "world3d must not reach into the link's ghost manager"


async def test_the_feed_follows_the_player_when_it_moves_far():
    d = world_with(60, line=True)
    clock, server, world, ep, tr = make_world(d)
    pump = Pump(clock, ep, tr)
    alice = server.login(world, 1, "alice")
    pump.add(A1, "alice")
    await pump.run(0.4)
    session = world.sessions[alice.id]
    assert len(session.queue) > 20
    already = set(created_objects(pump, A1)) | {o.state.name for o in session.link._objects.values()}
    session.position = (115.0, 0.0, 1.0)                 # across the world: the far end is now the near end
    session.version += 1
    await pump.run(1.5)
    fresh = [n for n in created_objects(pump, A1) if n not in already]
    assert fresh, "nothing new arrived"
    assert fresh[0] in {"O%03d" % i for i in range(50, 60)}, fresh[:3]


async def test_a_players_update_is_not_queued_behind_the_rest_of_the_world():
    d = world_with(250, spread=240.0)
    clock, server, world, ep, tr = make_world(d)
    pump = Pump(clock, ep, tr)
    alice = server.login(world, 1, "alice")
    server.login(world, 2, "bob")
    pump.add(A1, "alice")
    pump.add(A2, "bob")
    await pump.run(20, until=lambda: _ready(pump, A2))
    assert _ready(pump, A2)
    session = world.sessions[alice.id]
    assert len(session.queue) > 40, "alice still has most of the world to load"
    start = clock.t
    pump.clients[A2].set_position((5.0, 5.0, 1.0))

    def moved():
        return any(isinstance(e, GhostUpdated) and e.class_name == "GameObject" and e.state.name == "Player_bob"
                   and tuple(e.state.position) == (5.0, 5.0, 1.0) for e in pump.events[A1])
    await pump.run(5, until=moved)
    assert moved()
    assert clock.t - start < 1.0, "the update waited %.2f s" % (clock.t - start)
    assert session.queue                                             # and the world was still loading when it came


async def test_every_object_of_a_big_derived_sized_scene_arrives_and_none_twice():
    d = world_with(255)
    clock, server, world, ep, tr = make_world(d)
    pump = Pump(clock, ep, tr)
    server.login(world, 1, "alice")
    pump.add(A1, "alice")
    await pump.run(60, until=lambda: len(created_objects(pump, A1)) == 255)
    order = created_objects(pump, A1)
    assert len(order) == len(set(order)) == 255
