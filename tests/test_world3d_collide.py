"""A 3D mover against the 2D tiles: the correction reaches a client that keeps pushing, the axis-separated
slide, flush contact, no corner cutting, the speed clamp kept, and a refused step that never echoes a report
(world3d/world3d.py ``_take_moves``/``_nudged``, world3d/bridge.py ``collide``)."""
import math
import random
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("reborn_protocol.link3d")

from reborn_protocol.link3d import GhostUpdated, Link3D  # noqa: E402

from pygserver.player import Player  # noqa: E402
from pygserver.protocol.constants import PLTYPE  # noqa: E402
from pygserver.world3d import world3d as w3d  # noqa: E402
from pygserver.world3d.bridge import COLLISION_STEP_M  # noqa: E402
from pygserver.world3d.udp import Endpoint3D  # noqa: E402

from .test_world3d_bridge import WALL, box_hits_wall, derived, paint, rig, run  # noqa: E402,F401


#: The bridge reads positions on the 2D 1/16 grid (tilemap.to_world rounds); a stop is backed off half a step so
#: it lies on or before the tile edge's exact 3D coordinate, within this.
HALF_QUANTUM = 1.0 / 32
EDGE_EPS = 1e-9


def wall_x(rig):
    """The 3D x of a foot whose box just touches the wall column painted at 2D x = 40 (c0)."""
    return rig.bridge.point_for(40.0 - 2.5, 30.0, (0, 0))[0]


def linked(rig):
    paint(rig, "c0.nw", [40], range(64), WALL)
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    rig.clock.t += w3d.ADOPT_HOLD_S                       # the link's adoption of the 2D spot is no longer held
    return alice, rig.world.sessions[4]


# -- the correction reaches a client that keeps pushing ------------------------------------------------------


async def test_a_client_that_keeps_pushing_into_a_wall_gets_the_correction_not_its_own_report(rig):
    """Reports arrive faster (32 ms) than the server writes (50 ms): each must be checked on arrival, or the
    pending correction goes out carrying the client's own last report from inside the wall."""
    paint(rig, "c0.nw", [40], range(64), WALL)
    ep = Endpoint3D(rig.world, clock=rig.clock, secret=b"k" * 32)

    class Tr:
        sent = []

        def sendto(self, data, addr):
            self.sent.append((bytes(data), addr))

        def close(self):
            pass
    tr = Tr()
    ep.connection_made(tr)
    alice = Player(rig.server, 2, AsyncMock(), MagicMock())
    alice.send_raw = AsyncMock()
    alice.logged_in = alice.level_loaded = True
    alice.account_name = alice.nickname = "alice"
    alice.connection_type = PLTYPE.CLIENT3
    alice.session.writer = MagicMock()
    alice.session.writer.get_extra_info = lambda key: ("127.0.0.1", 50002)
    rig.server.players[2] = alice
    await alice.warp("c0.nw", 30.0, 30.0)
    rig.world.remember_login(alice, "pw")
    c = Link3D("alice", password="pw")
    c.start(rig.clock.t)
    addr = ("127.0.0.1", 40002)
    received = []
    t = [rig.clock.t, 0]

    async def step(push=None):
        # the client polls every 25 ms, the server ticks every 50 ms (its 20 Hz endpoint)
        t[0] = round(t[0] + 0.025, 6)
        t[1] += 1
        now = t[0]
        if push is not None and c.control_index >= 0:
            push()
        for d in c.poll(now):
            ep.receive(d, addr, now)
        if t[1] % 2 == 0:
            rig.clock.t = now
            await ep.tick(now)
        out, tr.sent[:] = list(tr.sent), []
        for data, a in out:
            if a == addr:
                c.datagram_received(data, now)
        for ev in c.drain_events():
            if isinstance(ev, GhostUpdated) and ev.index == c.control_index:
                received.append(tuple(ev.state.position))
    for _ in range(1200):
        await step()
        s = rig.world.sessions.get(2)
        if s is not None and c.control_index >= 0 and alice.presence_3d is not None and received:
            break
    s = rig.world.sessions[2]
    for _ in range(40):
        await step()
    limit = wall_x(rig)
    pred = [s.position[0]]
    received.clear()

    def push():                                        # a client that never takes a correction: 0.2 m a poll
        pred[0] += 0.2
        c.set_position((pred[0], s.position[1], s.position[2]))
    for _ in range(80):                                # 2 s of pushing
        await step(push)
    assert received, "no correction reached the client"
    assert max(p[0] for p in received) <= limit + EDGE_EPS           # never its own report from inside the wall
    assert received[-1][0] == pytest.approx(limit, abs=HALF_QUANTUM + 0.01)
    assert not rig.bridge.blocked(*s.position[:2]) and s.position[0] <= limit + EDGE_EPS


# -- the slide ---------------------------------------------------------------------------------------------


def test_a_step_stops_flush_against_the_wall(rig):
    alice, s = linked(rig)
    rig.move(alice, s.position[0] + 20.0, s.position[1])
    assert wall_x(rig) - HALF_QUANTUM - 0.01 <= s.position[0] <= wall_x(rig) + EDGE_EPS   # on or before the edge
    rig.settle()
    assert not box_hits_wall(rig, alice) and alice.x + 2.5 == pytest.approx(40.0, abs=1 / 16)


def test_a_diagonal_push_into_a_wall_slides_along_it(rig):
    alice, s = linked(rig)
    rig.move(alice, wall_x(rig) - 0.5, s.position[1])
    x0, y0 = s.position[:2]
    rig.move(alice, x0 + 3.0, y0 + 3.0)                # into the wall and along it
    assert wall_x(rig) - HALF_QUANTUM - 0.01 <= s.position[0] <= wall_x(rig) + EDGE_EPS
    assert s.position[1] == pytest.approx(y0 + 3.0)      # the part along the wall is kept whole
    assert rig.world.sessions[4].link.player.position == s.position


def test_the_slide_never_cuts_the_corner_between_two_diagonal_blocking_tiles(rig):
    # a wall down to tile (40, 30) and one from tile (41, 31) east: they touch only at a corner, and the
    # pocket north-east of them is closed on every other side (the map's edges)
    paint(rig, "c0.nw", [40], range(0, 31), WALL)
    paint(rig, "c0.nw", range(41, 64), [31], WALL)
    rig.player(4, "alice3d", x=30.0, y=40.0, link=True)
    rig.settle()
    b = rig.bridge
    a = b.point_for(36.0, 34.0, (0, 0))
    z = b.ground(*a)
    old = (a[0], a[1], z)
    for target in ((44.0, 25.0), (42.0, 28.0), (41.0, 29.5)):
        far = b.point_for(*target, (0, 0))
        end = b.collide(old, (far[0], far[1], z))
        assert not b.blocked(end[0], end[1])
        for k in range(201):                                    # the way it went is free all along
            f = k / 200
            assert not b.blocked(old[0] + (end[0] - old[0]) * f, old[1])
            assert not b.blocked(end[0], old[1] + (end[1] - old[1]) * f)
        ox, oy = b.origin_for(end[0], end[1])                   # the 2D box: x + 0.5 .. 2.5, y + 1 .. 3
        assert not (ox + 0.5 >= 41.0 and oy + 3.0 <= 31.0)      # not in the pocket


def test_the_slide_keeps_within_the_requested_step_and_never_ends_blocked(rig):
    paint(rig, "c0.nw", [40], range(64), WALL)
    paint(rig, "c0.nw", range(20, 41), [20], WALL)
    rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    b = rig.bridge
    rng = random.Random(7)
    start = b.point_for(33.0, 26.0, (0, 0))
    old = (start[0], start[1], b.ground(*start))
    for _ in range(400):
        d = rng.uniform(0.05, 6.0)
        a = rng.uniform(0, math.tau)
        new = (old[0] + d * math.cos(a), old[1] + d * math.sin(a), old[2])
        got = b.collide(old, new)
        assert abs(got[0] - old[0]) <= abs(new[0] - old[0]) + 1e-9
        assert abs(got[1] - old[1]) <= abs(new[1] - old[1]) + 1e-9
        assert math.dist(got[:2], old[:2]) <= d + 1e-9
        assert not b.blocked(got[0], got[1])
        old = got


def test_samples_are_finer_than_a_tile():
    assert COLLISION_STEP_M < 1.0


# -- a step refused outright -------------------------------------------------------------------------------


def test_a_step_refused_outright_moves_a_centimetre_back_never_onto_a_report(rig):
    alice, s = linked(rig)
    rig.move(alice, s.position[0] + 20.0, s.position[1])
    flush = s.position
    rig.move(alice, flush[0] + 0.5, flush[1])           # straight into the wall from flush: nowhere to go
    assert s.position != flush and s.position[1] == pytest.approx(flush[1])
    assert flush[0] - s.position[0] == pytest.approx(w3d.CORRECTION_NUDGE_M)
    assert not rig.bridge.blocked(*s.position[:2])
    assert s.link.player.position == s.position           # what the client is told
    clamped = rig.world.stats.moves_clamped
    rig.move(alice, s.position[0], s.position[1])         # staying put is no clamp
    assert rig.world.stats.moves_clamped == clamped


# -- a mover that starts against a wall is let out, never through it ---------------------------------------


def placed_by_a_server_move(rig, x, y):
    """A linked player whose 2D body a server or script warp puts at (x, y) on c0; the hold is over."""
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    run(alice.warp("c0.nw", x, y))
    rig.tick()
    rig.tick()
    rig.settle()
    rig.clock.t += w3d.ADOPT_HOLD_S + 0.1
    return alice, s


@pytest.mark.parametrize("extra", [[], [(38, 20)]])
def test_a_server_move_into_a_wall_is_freed_on_the_near_side_and_pushing_cannot_cross(rig, extra):
    paint(rig, "c0.nw", [40], range(64), WALL)               # a full-height wall: west and east are apart
    for tx, ty in extra:                                     # a tile the box also touches, west of the wall
        paint(rig, "c0.nw", [tx], [ty], WALL)
    alice, s = placed_by_a_server_move(rig, 38.25, 19.5)     # 2D box x 38.75..40.75: 0.75 into the wall
    b = rig.bridge
    assert not b.blocked(*s.position[:2]) and s.position[0] <= wall_x(rig) + 1e-9
    for dx, dy in ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0)) * 4:
        rig.clock.t += 0.05
        rig.move(alice, s.position[0] + dx, s.position[1] + dy)
        assert s.position[0] <= wall_x(rig) + 1e-9 and not b.blocked(*s.position[:2])
    rig.settle()
    assert alice.x + 2.5 <= 40.0 + 1e-6                      # the 2D body stayed west of the wall too


def test_a_concave_corner_cannot_be_left_through_the_wall(rig):
    paint(rig, "c0.nw", [40], range(0, 64), WALL)
    paint(rig, "c0.nw", range(20, 41), [20], WALL)
    alice, s = placed_by_a_server_move(rig, 38.25, 19.5)
    b = rig.bridge
    for dx, dy in ((-3.0, 0.0), (0.0, 3.0), (-3.0, 3.0), (3.0, 0.0), (0.0, -3.0)):
        rig.clock.t += 0.2
        rig.move(alice, s.position[0] + dx, s.position[1] + dy)
        ox, oy = b.origin_for(*s.position[:2])
        assert not b.blocked(*s.position[:2]) and ox + 2.5 <= 40.0 + 1e-6
        assert oy + 3.0 <= 20.0 + 1e-6 or oy + 1.0 >= 21.0 - 1e-6     # on one side of the row-20 wall
    first_side = b.origin_for(*s.position[:2])[1] + 1.0 >= 21.0 - 1e-6
    for _ in range(20):
        rig.clock.t += 0.05
        rig.move(alice, s.position[0], s.position[1] + 1.0)  # north (3D +y) against the row-20 wall
    assert (b.origin_for(*s.position[:2])[1] + 1.0 >= 21.0 - 1e-6) == first_side


def test_a_mover_embedded_a_quarter_metre_comes_out_on_its_shallow_side(rig):
    paint(rig, "c0.nw", range(40, 43), range(64), WALL)       # a wall 3 tiles thick
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    rig.clock.t += w3d.ADOPT_HOLD_S + 0.1
    flush = wall_x(rig)
    s.position = (flush + 0.25, s.position[1], s.position[2])  # a quarter metre into the wall's west face
    rig.move(alice, s.position[0] + 5.0, s.position[1])       # the client pushes east: ignored
    assert s.position[0] == pytest.approx(flush) and not rig.bridge.blocked(*s.position[:2])


def test_a_mover_deep_in_a_mass_stays_and_its_reports_cost_one_search(rig):
    paint(rig, "c0.nw", range(10, 40), range(5, 45), WALL)   # 30 x 40 tiles: no free spot within 8 tiles
    alice = rig.player(4, "alice3d", x=50.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    rig.clock.t += w3d.ADOPT_HOLD_S + 0.1
    deep = rig.bridge.point_for(23.5, 23.0, (0, 0))
    s.position = (deep[0], deep[1], s.position[2])
    searches = rig.bridge.stats.escape_searches
    for k in range(50):
        rig.clock.t += 0.032
        rig.move(alice, s.position[0] + (-1.0) ** k, s.position[1] + 0.5)
    assert (s.position[0], s.position[1]) == deep              # refused in every direction
    assert rig.bridge.stats.escape_searches == searches + 1    # 50 reports, one search
    paint(rig, "c0.nw", range(29, 33), range(27, 32), 0)      # a hollow opens within reach: searched again
    rig.move(alice, s.position[0] + 1.0, s.position[1])
    assert rig.bridge.stats.escape_searches == searches + 2
    assert not rig.bridge.blocked(*s.position[:2])             # and the server put it there


def test_the_nudge_never_goes_into_a_blocking_tile(rig):
    paint(rig, "c0.nw", [40], range(64), WALL)
    alice, s = placed_by_a_server_move(rig, 30.0, 30.0)
    stuck = (wall_x(rig) + 0.1, s.position[1], s.position[2])  # inside: the server has not freed it yet
    assert w3d.World3D._nudged(rig.world, stuck, (stuck[0] - 1.0, stuck[1], stuck[2])) == stuck


# -- a server move is not undone by reports written before the client saw it --------------------------------


def test_a_report_written_before_a_server_move_does_not_undo_it(rig):
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    before = s.position
    run(alice.warp("c0.nw", 45.0, 30.0))                  # a server or script warp 15 tiles east
    rig.tick()
    rig.tick()
    rig.settle()
    adopted = s.position
    assert adopted[0] - before[0] > 10.0
    rig.move(alice, before[0] + 0.3, before[1])           # in flight from before the client saw the warp
    rig.settle()
    assert s.position == adopted and s.link.player.position == adopted
    rig.move(alice, adopted[0] + 0.4, adopted[1])         # the client took the move: reports count again
    assert s.position[0] == pytest.approx(adopted[0] + 0.4)
    assert s.hold is None


def test_the_hold_on_a_server_move_ends_after_two_seconds(rig):
    alice = rig.player(4, "alice3d", x=30.0, y=30.0, link=True)
    rig.settle()
    s = rig.world.sessions[4]
    run(alice.warp("c0.nw", 45.0, 30.0))
    rig.tick()
    rig.tick()
    adopted = s.position
    rig.clock.t += w3d.ADOPT_HOLD_S + 0.1
    rig.move(alice, adopted[0] - 3.0, adopted[1])         # a client that never takes it is clamped as usual
    assert s.position[0] == pytest.approx(adopted[0] - 3.0)


# -- the nudge is paid from the speed budget ----------------------------------------------------------------


def test_the_nudge_is_paid_from_the_speed_budget(rig):
    alice, s = linked(rig)
    rig.move(alice, s.position[0] + 20.0, s.position[1])
    flush = s.position
    s.move_budget, s.move_budget_at = 0.0, rig.clock.t    # the budget is spent
    rig.move(alice, flush[0] + 0.5, flush[1])
    assert s.position == flush                            # no free centimetre at the datagram cap
    s.move_budget = 1.0
    rig.move(alice, flush[0] + 0.5, flush[1])
    assert flush[0] - s.position[0] == pytest.approx(w3d.CORRECTION_NUDGE_M)
    assert s.move_budget == pytest.approx(1.0 - 0.5 - w3d.CORRECTION_NUDGE_M)
