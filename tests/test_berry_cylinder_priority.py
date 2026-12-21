"""Hard-coded forward cylinder-vision berry priority."""

from __future__ import annotations

from agent.planner import Planner
from agent.shared_memory import SharedMemory
from tests.test_defender_combat import FakeClient, st

P = (-63200.0, 196500.0, -1780.0)  # pioneer faces yaw 0 (+X)


def berry(bid, dx, dy=0.0, **kw):
    return dict({"id": bid, "item": "Paleberry", "position": {"x": P[0] + dx, "y": P[1] + dy, "z": P[2]}}, **kw)


def run(state, n=3):
    c = FakeClient(states=[dict(state, game_time_seconds=100.0 + i) for i in range(n)])
    p = Planner(client=c, memory=SharedMemory(), self_improver=None)
    for _ in range(n):
        p.step()
    return c, p


def berry_moves(c, b):
    q = b["position"]
    return [m for m in c.calls if m[0] == "move" and abs(m[1][0] - q["x"]) < 1 and abs(m[1][1] - q["y"]) < 1]


def picked(c, b):
    return bool(berry_moves(c, b)) or ("interact", (b["id"],), {}) in c.calls


def test_berry_ahead_in_forward_cylinder_is_prioritized_over_mining():
    b = berry("Berry_ahead", 800.0, 150.0)
    s = st(mining=True)
    s["berries"] = [b]
    c, _ = run(s)
    assert berry_moves(c, b)


def test_close_berry_ahead_is_picked_with_e_and_interact():
    b = berry("Berry_close", 200.0)
    s = st(moving=False)
    s["nearby_pickups"] = [b]
    c, _ = run(s, n=1)
    assert ("E", "tap") in c.keys
    assert ("interact", ("Berry_close",), {}) in c.calls


def test_berry_behind_or_outside_lateral_radius_does_not_hijack():
    for b in (berry("Berry_behind", -600.0), berry("Berry_side", 500.0, 450.0), berry("Berry_far", 1500.0)):
        s = st()
        s["berries"] = [b]
        c, _ = run(s)
        assert not picked(c, b), b["id"]


def test_depleted_berry_is_not_revisited():
    b = berry("Berry_picked", 300.0, picked=True)
    s = st(moving=False)
    s["berries"] = [b]
    c, _ = run(s)
    assert not picked(c, b)
    b2 = berry("Berry_gone", 300.0)
    s = st(moving=False)
    s["berries"] = [b2]
    s["last_pickup"] = {"item": "Paleberry", "kind": "berry", "position": dict(b2["position"])}
    c, _ = run(s)
    assert not picked(c, b2)


def test_nearby_hostile_overrides_berry_priority():
    b = berry("Berry_ahead", 600.0)
    s = st()
    s["berries"] = [b]
    s["nearby_creatures"] = [{"id": "Hog2", "hostile": True, "alive": True,
                              "position": {"x": P[0] + 900.0, "y": P[1] + 300.0, "z": P[2]}}]
    c, _ = run(s)
    assert not picked(c, b)


def test_poison_gas_overrides_berry_priority():
    b = berry("Berry_ahead", 600.0)
    s = st()
    s["berries"] = [b]
    s["poison_clouds"] = [{"position": {"x": P[0] + 300.0, "y": P[1], "z": P[2]}, "radius_cm": 800.0}]
    c, _ = run(s)
    assert not picked(c, b)


def test_sora_pause_or_override_overrides_berry_priority():
    b = berry("Berry_ahead", 600.0)
    s = st()
    s["berries"] = [b]
    s["autopilot_paused"] = True
    s["pause_reason"] = "Paused by Sora"
    c, _ = run(s)
    assert not picked(c, b)
    s = st()
    s["berries"] = [b]
    s["manual_override"] = True
    c, _ = run(s)
    assert not picked(c, b)
