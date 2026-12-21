"""Wall/cliff bounce detection + lateral detour routing (live failure 2026-12-19 near (-63204, 196539))."""

from __future__ import annotations

import math

from agent.planner import Planner, Task
from agent.self_improve import SelfImprover
import tempfile
from agent.wall_detour import WallDetourRouter, dist2d, lateral_waypoint

GOAL = {"x": -80089.1875, "y": 204746.5, "z": 1544.53}
NODE = "BP_ResourceNode575"

# Exact live coordinates from a recorded live run
BOUNCE = [
    (-63204, 196539, -1756),
    (-63240, 196476, -1571),
    (-63234, 196396, -1784),
    (-63204, 196539, -1756),
    (-63233, 196489, -1572),
    (-63236, 196388, -1784),
]


def st(pos, t, status="moving", target=GOAL, mining=False):
    x, y, z = pos
    return {
        "ok": True,
        "game_time_seconds": t,
        "is_mining": mining,
        "movement": {"status": status, "has_target": status == "moving", "target": dict(target)},
        "pioneer": {"position": {"x": float(x), "y": float(y), "z": float(z)}, "health": 100,
                    "inventory": [{"item": "Iron Ore", "amount": 100}] * 4 + [{"item": "Limestone", "amount": 60}]},
        "resource_nodes": [
            {"id": NODE, "resource": "Limestone", "distance": math.hypot(GOAL["x"] - x, GOAL["y"] - y),
             "position": dict(GOAL), "occupied": False},
            {"id": "BP_ResourceNode554", "resource": "Limestone", "distance": 26000.0,
             "position": {"x": -37142.0, "y": 201538.0, "z": -3056.0}, "occupied": False},
        ],
    }


class FakeClient:
    def __init__(self):
        self.moves = []
        self.calls = []

    def move(self, x, y, z, acceptance_radius=200.0):
        self.moves.append((x, y, z))
        return {"ok": True}

    def __getattr__(self, name):
        def any_call(*a, **kw):
            self.calls.append(name)
            return {"ok": True}
        return any_call


def feed_bounce(router, start_t=3600.0, n=8, goal=GOAL, node=NODE, status="moving"):
    actions = []
    for i in range(n):
        a = router.observe(st(BOUNCE[i % len(BOUNCE)], start_t + 1.5 * i, status=status), goal, node)
        actions.append(a)
    return actions


def test_live_bounce_detected_while_moving_with_z_jumps():
    r = WallDetourRouter()
    actions = feed_bounce(r)
    hits = [a for a in actions if a]
    assert len(hits) == 1, actions
    a = hits[0]
    assert a["type"] == "detour"
    assert a["reason"].startswith("wall/cliff bounce stall")
    # detection happened only after >= 6 s of window
    idx = actions.index(a)
    assert idx * 1.5 >= 6.0
    zs = [b[2] for b in BOUNCE]
    assert max(zs) - min(zs) >= 200  # Z really bounced by >200cm in the reproduced data


def test_detour_is_lateral_and_backs_off():
    r = WallDetourRouter()
    a = [x for x in feed_bounce(r) if x][0]
    wp = a["waypoint"]
    spot = a["spot"]
    # sideways offset relative to the goal direction is large (>= 1200cm)
    dx, dy = GOAL["x"] - spot["x"], GOAL["y"] - spot["y"]
    n = math.hypot(dx, dy)
    ux, uy = dx / n, dy / n
    wx, wy = wp["x"] - spot["x"], wp["y"] - spot["y"]
    along = wx * ux + wy * uy
    lateral = abs(-wx * uy + wy * ux)
    assert lateral >= 1200.0, lateral
    assert -450.0 <= along <= 0.0, along  # backed off slightly, not toward the wall
    assert a["side"] == "left"


def test_lateral_then_forward_then_resume_toward_target():
    r = WallDetourRouter()
    a = [x for x in feed_bounce(r) if x][0]
    lat = a["waypoint"]
    t = 3700.0
    # walking toward the lateral waypoint: progressing, no stall
    out = []
    steps = 6
    start = a["spot"]
    for i in range(1, steps + 1):
        f = i / steps
        p = (start["x"] + (lat["x"] - start["x"]) * f, start["y"] + (lat["y"] - start["y"]) * f, -1780)
        out.append(r.observe(st(p, t + 1.5 * i), GOAL, NODE))
    fwd = [o for o in out if o]
    assert len(fwd) == 1 and fwd[0]["type"] == "forward", out
    fw = fwd[0]["waypoint"]
    # forward waypoint continues past the obstacle in the goal direction
    assert dist2d(fw, GOAL) < dist2d(lat, GOAL)
    assert r.phase == "forward"
    out2 = []
    for i in range(1, steps + 1):
        f = i / steps
        p = (lat["x"] + (fw["x"] - lat["x"]) * f, lat["y"] + (fw["y"] - lat["y"]) * f, -1780)
        out2.append(r.observe(st(p, t + 20 + 1.5 * i), GOAL, NODE))
    res = [o for o in out2 if o]
    assert len(res) == 1 and res[0]["type"] == "resume", out2
    assert res[0]["waypoint"]["x"] == GOAL["x"] and res[0]["waypoint"]["y"] == GOAL["y"]
    assert r.phase == "idle"


def test_repeated_failures_escalate_side_and_radius_then_give_up():
    r = WallDetourRouter()
    sides, radii, kinds = [], [], []
    t = 3600.0
    for episode in range(6):
        acts = feed_bounce(r, start_t=t)
        t += 40.0
        for a in acts:
            if a:
                kinds.append(a["type"])
                if a["type"] == "detour":
                    sides.append(a["side"])
                    radii.append(a["lateral_cm"])
    assert kinds[:5] == ["detour"] * 4 + ["give_up"] and set(kinds[5:]) <= {"blocked_again"}, kinds
    assert sides == ["left", "right", "left", "right"], sides
    assert radii[2] > radii[0] and radii[3] > radii[1], radii
    assert NODE in r.gave_up_nodes


def test_normal_steady_walking_does_not_trigger():
    r = WallDetourRouter()
    x, y = -61806.0, 194369.0
    dx, dy = GOAL["x"] - x, GOAL["y"] - y
    n = math.hypot(dx, dy)
    for i in range(30):
        # ~480 cm/s like the live walk, 1.5 s ticks
        p = (x + dx / n * 720 * i, y + dy / n * 720 * i, -1895 + (i % 3) * 20)
        assert r.observe(st(p, 3500 + 1.5 * i), GOAL, NODE) is None


def test_slow_walking_does_not_trigger():
    r = WallDetourRouter()
    for i in range(30):
        # 80 cm/s crawl still covers > 300cm in 6s
        assert r.observe(st((-61806.0 - 120 * i, 194369.0, -1895), 3500 + 1.5 * i), GOAL, NODE) is None


def test_standing_cancelled_or_mining_does_not_trigger():
    r = WallDetourRouter()
    for i in range(10):
        assert r.observe(st((-61806, 194369, -1895), 3500 + 1.5 * i, status="cancelled"), GOAL, NODE) is None
    r2 = WallDetourRouter()
    for i in range(10):
        p = BOUNCE[i % len(BOUNCE)]
        s = st(p, 3500 + 1.5 * i, mining=True)
        assert r2.observe(s, GOAL, NODE) is None


def test_remembered_spot_blocks_straight_line_rerun():
    r = WallDetourRouter()
    feed_bounce(r)
    assert r.blocked_spots
    back = {"x": -61806.0, "y": 194369.0, "z": -1895.0}
    assert r.straight_line_blocked(back, GOAL) is not None
    far_side = {"x": -61806.0, "y": 190000.0, "z": -1895.0}
    other_goal = {"x": -60000.0, "y": 185000.0, "z": 0.0}
    assert r.straight_line_blocked(far_side, other_goal) is None


def _planner():
    c = FakeClient()
    p = Planner(client=c, self_improver=SelfImprover(state_dir=tempfile.mkdtemp(prefix="walltest_")))
    p._mining_target_id = NODE
    p.wall_router = WallDetourRouter()  # isolate from anything learned in the shared pytest state dir
    return p, c


def test_planner_issues_detour_move_and_holds_straight_line():
    p, c = _planner()
    consumed = []
    for i in range(8):
        consumed.append(p._handle_wall_detour(st(BOUNCE[i % len(BOUNCE)], 3600 + 1.5 * i)))
    assert any(consumed)
    assert len(c.moves) == 1
    assert p.wall_router.detour_active()
    # while detouring, the mining approach must not re-issue the straight line to the node
    s = st(BOUNCE[0], 3620.0, status="arrived")
    assert p._approach_position(s, GOAL, 340.0) is False
    assert len(c.moves) == 1


def test_planner_gives_up_node_after_failed_detours_and_reroutes():
    p, c = _planner()
    t = 3600.0
    for episode in range(6):
        for i in range(8):
            p._handle_wall_detour(st(BOUNCE[i % len(BOUNCE)], t + 1.5 * i))
        t += 40.0
    assert NODE in p.ore_access.unreachable
    assert p._mining_target_id is None
    # a new target is issued even though the old move is still 'moving' toward the blocked node
    new_goal = {"x": -37142.0, "y": 201538.0, "z": -3056.0}
    s = st(BOUNCE[0], t)
    p._approach_position(s, new_goal, 340.0)
    assert c.moves[-1][:2] == (new_goal["x"], new_goal["y"])


def test_wall_stall_recorded_in_self_improvement(tmp_path):
    from agent.self_improve import SelfImprover
    si = SelfImprover(state_dir=tmp_path)
    p, c = _planner()
    p.self_improver = si
    for i in range(8):
        p._handle_wall_detour(st(BOUNCE[i % len(BOUNCE)], 3600 + 1.5 * i))
    si.checkpoint("test")
    import json
    prof = json.loads((tmp_path / "learned_profile.json").read_text(encoding="utf-8"))
    assert prof["wall_stalls"], prof
    rec = prof["wall_stalls"][-1]
    assert rec["node_id"] == NODE
    assert abs(rec["x"] + 63204) < 120 and abs(rec["y"] - 196539) < 200


# ---------------------------------------------------------------- learning across runs
def _bounce_until_detour(p, t):
    for i in range(8):
        p._handle_wall_detour(st(BOUNCE[i % len(BOUNCE)], t + 1.5 * i))


def _walk(a, b, n):
    return [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n, -1780) for i in range(1, n + 1)]


def test_cleared_detour_side_and_radius_saved_to_profile(tmp_path):
    import json
    from agent.self_improve import SelfImprover
    si = SelfImprover(state_dir=tmp_path)
    p, c = _planner()
    p.self_improver = si
    _bounce_until_detour(p, 3600.0)
    assert p.wall_router.phase == "lateral"
    lat = p.wall_router.lateral
    fwd = p.wall_router.forward
    spot = dict(p.wall_router.origin)
    t = 3620.0
    for q in _walk((spot["x"], spot["y"]), (lat["x"], lat["y"]), 4):
        p._handle_wall_detour(st(q, t))
        t += 1.5
    assert p.wall_router.phase == "forward"
    for q in _walk((lat["x"], lat["y"]), (fwd["x"], fwd["y"]), 4):
        p._handle_wall_detour(st(q, t))
        t += 1.5
    assert p.wall_router.phase == "idle"
    prof = json.loads((tmp_path / "learned_profile.json").read_text(encoding="utf-8"))
    zones = prof["wall_zones"]
    assert len(zones) == 1, zones
    z = zones[0]
    assert z["preferred_side"] == "left" and z["preferred_lateral_cm"] == 1500.0
    assert z["cleared"] == 1 and z["node_id"] == NODE and z["stalls"] == 1
    assert prof["wall_stalls"], "stall coordinate recorded"


def test_learned_zone_loaded_on_startup_and_proactive_detour(tmp_path):
    import json
    from agent.self_improve import SelfImprover
    (tmp_path / "learned_profile.json").write_text(json.dumps({
        "version": 1, "runs": 1,
        "wall_zones": [{"x": -63233, "y": 196489, "z": -1572, "node_id": NODE, "stalls": 1,
                        "preferred_side": "right", "preferred_lateral_cm": 2100.0, "cleared": 1,
                        "failed": [], "unreachable": False}]}), encoding="utf-8")
    c = FakeClient()
    p = Planner(client=c, self_improver=SelfImprover(state_dir=tmp_path))
    p._mining_target_id = NODE
    assert len(p.wall_router.learned) == 1
    assert "1 learned wall/cliff spot(s)" in p.self_improve_startup
    # walking from the Iron node toward the Limestone node: detour before reaching the wall
    start = (-61806.0, 194369.0)
    spot = (-63233.0, 196489.0)
    triggered = None
    for i, q in enumerate(_walk(start, spot, 12)[:11]):
        if p._handle_wall_detour(st(q, 3600 + 1.5 * i)):
            triggered = q
            break
    assert triggered is not None, "no proactive detour"
    d = math.hypot(triggered[0] - spot[0], triggered[1] - spot[1])
    assert d > 400.0, d  # steered away before arriving at the wall
    assert len(c.moves) == 1
    wp = c.moves[0]
    # learned preference was 'right'
    dx, dy = GOAL["x"] - spot[0], GOAL["y"] - spot[1]
    n = math.hypot(dx, dy)
    cross_left = -(wp[0] - spot[0]) * dy / n + (wp[1] - spot[1]) * dx / n
    assert cross_left < -1500.0, cross_left  # on the right side, ~2100cm out


def test_learned_unreachable_node_skipped_on_startup(tmp_path):
    import json
    from agent.self_improve import SelfImprover
    (tmp_path / "learned_profile.json").write_text(json.dumps({
        "version": 1, "runs": 1,
        "wall_zones": [{"x": -63233, "y": 196489, "z": -1572, "node_id": NODE, "unreachable": True}]}),
        encoding="utf-8")
    p = Planner(client=FakeClient(), self_improver=SelfImprover(state_dir=tmp_path))
    assert NODE in p.ore_access.unreachable


def test_give_up_marks_zone_unreachable_in_profile(tmp_path):
    import json
    from agent.self_improve import SelfImprover
    p, c = _planner()
    p.self_improver = SelfImprover(state_dir=tmp_path)
    t = 3600.0
    for _ in range(6):
        _bounce_until_detour(p, t)
        t += 40.0
    prof = json.loads((tmp_path / "learned_profile.json").read_text(encoding="utf-8"))
    assert prof["wall_zones"][0]["unreachable"] is True
    assert len([f for f in prof["wall_zones"][0]["failed"]]) >= 3


def test_slide_along_wall_toward_detour_leg_detected():
    """Live 20:05: forward-leg target (-65549, 195901); pioneer slid along y 1954xx-1961xx without closing."""
    r = WallDetourRouter()
    r.phase = "forward"
    r.node_id = NODE
    r.goal = dict(GOAL)
    fwd = {"x": -65548.7, "y": 195900.5, "z": -1784.0}
    r.forward = dict(fwd)
    r.lateral = {"x": -63576.0, "y": 194927.0, "z": -1784.0}
    slide = [(-63296, 195010, -1920), (-63311, 195142, -1920), (-63284, 195440, -1765), (-63045, 195485, -1920),
             (-63119, 196043, -1920), (-63132, 195686, -1920), (-63060, 195873, -1920), (-62952, 196041, -1920),
             (-63015, 196140, -1919), (-63139, 195541, -1920)]
    acts = [r.observe(st(p, 4173 + 1.5 * i, target=fwd), GOAL, NODE) for i, p in enumerate(slide)]
    hits = [a for a in acts if a]
    assert hits and hits[0]["type"] == "detour", acts
    assert hits[0]["in_detour"] is True


def test_cpp_stuck_during_detour_leg_escalates_and_does_not_freeze():
    """Live 20:09: forward leg ended move=stuck at (-63291, 194989) while a detour was active."""
    p, c = _planner()
    _bounce_until_detour(p, 3600.0)
    assert p.wall_router.phase == "lateral"
    first = c.moves[-1]
    s = st((-63291, 194989, -1920), 3630.0, status="stuck")
    s["movement"]["has_target"] = False
    assert p._handle_wall_detour(s) is True
    assert len(c.moves) == 2
    assert c.moves[-1] != first
    assert p.wall_router.detour_active()
    # repeated stuck legs eventually give the node up and release the detour hold
    t = 3640.0
    for _ in range(5):
        s = st((-63291, 194989, -1920), t, status="stuck")
        s["movement"]["has_target"] = False
        p._handle_wall_detour(s)
        t += 5
    assert not p.wall_router.detour_active()
    assert NODE in p.ore_access.unreachable
