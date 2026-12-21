
"""Nearest-only enemy remains pickup right after a kill."""

from __future__ import annotations

from agent.planner import Planner
from agent.shared_memory import SharedMemory
from tests.test_defender_combat import FakeClient, hog, st

P = (-63200.0, 196500.0, -1780.0)


def remains(dx, item="Hog Remains"):
    return {"id": f"Pickup_{int(dx)}", "item": item, "position": {"x": P[0] + dx, "y": P[1], "z": P[2]}}


def planner(client):
    return Planner(client=client, memory=SharedMemory(), self_improver=None)


def after_kill(after: dict, last_seen_dx: float | None = None):
    # Fight a hog 500 cm away; it dies (gone) or, with last_seen_dx, is last seen that far away.
    fight = st(t=101.0, hostiles=[hog()])
    gone = st(t=103.0, hostiles=[hog(x=P[0] + last_seen_dx)] if last_seen_dx else [])
    return FakeClient(states=[fight, gone, dict(after, game_time_seconds=104.0), dict(after, game_time_seconds=104.5),
                              dict(after, game_time_seconds=105.0), dict(after, game_time_seconds=105.5)])


def run(p, n=6):
    for _ in range(n):
        p.step()


def moves(c):
    return [m for m in c.calls if m[0] == "move"]


def test_close_remains_right_after_kill_are_picked_up():
    after = st(t=106.0, hostiles=[], moving=False)
    after["nearby_pickups"] = [remains(450.0), remains(200.0, item="Spitter Remains")]
    c = after_kill(after)
    run(planner(c))
    assert ("E", "tap") in c.keys
    assert ("interact", ("Pickup_200",), {}) in c.calls  # the nearest one
    assert not any(m[1][0] == P[0] + 450.0 for m in moves(c))


def test_distant_remains_are_skipped_and_task_continues():
    after = st(t=106.0, hostiles=[], moving=False)
    after["nearby_pickups"] = [remains(1800.0)]
    c = after_kill(after, last_seen_dx=3000.0)
    p = planner(c)
    run(p)
    assert p.defender.combat.phase == "idle"
    assert not any(m[1][0] in (P[0] + 1800.0, P[0] + 3000.0) for m in moves(c))
    assert ("E", "tap") not in c.keys
    assert not any(x[0] == "interact" for x in c.calls)


def test_nearby_hostile_blocks_remains_pickup():
    after = st(t=106.0, hostiles=[], moving=False)
    after["nearby_pickups"] = [remains(200.0)]
    after["nearby_creatures"] = [{"id": "Hog2", "hostile": True, "alive": True,
                                  "position": {"x": P[0] + 900.0, "y": P[1], "z": P[2]}}]
    c = after_kill(after)
    run(planner(c))
    assert ("E", "tap") not in c.keys
    assert not any(x[0] == "interact" for x in c.calls)


def test_manual_override_blocks_remains_pickup():
    after = st(t=106.0, hostiles=[], moving=False)
    after["nearby_pickups"] = [remains(200.0)]
    after["autopilot_paused"] = True
    after["pause_reason"] = "Paused by Sora"
    c = after_kill(after)
    run(planner(c))
    assert ("E", "tap") not in c.keys
    assert not any(x[0] == "interact" for x in c.calls)
