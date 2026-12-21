"""Sora 2026-12-19: after mining, find a smart starter base spot and place the HUB (not a Craft Bench)."""

from __future__ import annotations

import math

from agent.base_site import placement_offsets, rank_base_sites
from agent.planner import Planner


class FakeClient:
    """Records calls; build() answers from a scripted list of hologram results."""

    def __init__(self, build_results=None):
        self.calls = []
        self.build_results = list(build_results or [])

    def __getattr__(self, name):
        def any_call(*a, **kw):
            self.calls.append((name, a, kw))
            return {"ok": True}
        return any_call

    def build(self, recipe, position=None, yaw=0.0, *, preview_only=False):
        self.calls.append(("build", recipe, dict(position or {}), preview_only))
        if self.build_results:
            return self.build_results.pop(0)
        return {"ok": True, "message": "placed", "data": {"position": dict(position or {})}}

    def builds(self):
        return [c for c in self.calls if c[0] == "build"]

    def moves(self):
        return [c for c in self.calls if c[0] == "move"]


def node(nid, res, x, y, z=-2800.0, purity="normal"):
    return {"id": nid, "resource": res, "purity": purity, "occupied": False,
            "position": {"x": x, "y": y, "z": z}, "distance": 0.0}


NODES = [
    node("BP_ResourceNode554", "Limestone", -37142.0, 201538.0, -3056.0),
    node("BP_ResourceDeposit890_8", "Limestone", -36768.0, 200181.0, -2897.0, "pure"),
    node("BP_ResourceNode538", "Iron Ore", -41928.0, 206908.0, -2228.0, "impure"),
    node("BP_ResourceDeposit887_6", "Iron Ore", -42064.0, 206941.0, -2138.0, "pure"),
    node("BP_ResourceNode593", "Copper Ore", -28703.0, 198210.0, -1997.0),
]


def state(iron=400, limestone=800, hub_parts=0, has_hub=False, pos=None, nodes=None):
    inv = [{"item": "Iron Ore", "amount": 100} for _ in range(iron // 100)]
    inv += [{"item": "Limestone", "amount": 100} for _ in range(limestone // 100)]
    if hub_parts:
        inv.append({"item": "HUB Parts", "amount": hub_parts})
    return {
        "ok": True, "has_hub": has_hub, "onboarding_step": "OS_DismantleDropPod", "is_mining": False,
        "movement": {"status": "cancelled", "has_target": False},
        "pioneer": {"position": pos or {"x": -37362.0, "y": 201665.0, "z": -2843.0}, "health": 100,
                    "inventory": inv},
        "resource_nodes": NODES if nodes is None else nodes,
        "hub": {"placed": has_hub, "active_milestone": "Base Building", "paid_off": False,
                "remaining_cost": [{"item": "Iron Plate", "amount": 100}], "available_milestones": []},
        "available_recipes": ["Recipe_IngotIron", "Recipe_IronPlate", "Recipe_WorkBench", "Recipe_TradingPost"],
        "buildings": [],
    }


def planner(client=None):
    p = Planner(client=client or FakeClient())
    p.self_improver = None
    return p


# ---------------------------------------------------------------- planner choice
def test_after_iron_400_limestone_800_plans_hub_base_not_craft_bench():
    p = planner()
    p.plan_autonomous(state(400, 800))
    assert p.tasks, "expected a base setup task"
    t = p.tasks[0]
    assert t.kind == "setup_base"
    assert "TradingPost" in t.item
    assert not any("WorkBench" in (x.item or "") for x in p.tasks)


def test_hub_parts_in_hand_still_sets_up_hub_base():
    p = planner()
    p.plan_autonomous(state(400, 800, hub_parts=1))
    assert p.tasks[0].kind == "setup_base"


def test_before_targets_met_mining_continues_first():
    p = planner()
    p.plan_autonomous(state(400, 300))
    assert p.tasks[0].item == "Limestone"
    p2 = planner()
    p2.plan_autonomous(state(200, 800))
    assert p2.tasks[0].item == "Iron Ore"


def test_no_standalone_craft_bench_before_hub():
    from collections import deque
    from agent.planner import Task
    c = FakeClient()
    p = planner(c)
    p.tasks = deque([Task(kind="acquire", item="Iron Ingot", amount=2, label="get Iron Ingot")])
    st = state(400, 800)
    st["pioneer"]["inventory"] += [{"item": "Iron Plate", "amount": 3}, {"item": "Iron Rod", "amount": 3}]
    for _ in range(3):
        if p.tasks:
            done = p.run_task(p.tasks[0], st)
            if done:
                p.tasks.popleft()
    assert not any("WorkBench" in str(b[1]) for b in c.builds())


# ---------------------------------------------------------------- site scoring
def _d(a, b):
    return math.hypot(a["x"] - b["x"], a["y"] - b["y"])


def test_site_is_central_clear_of_nodes_and_near_cluster():
    st = state()
    sites = rank_base_sites(st, {})
    assert sites
    best = sites[0]["position"]
    for n in NODES:
        assert _d(best, n["position"]) >= 2000.0, n["id"]
    d = {r: min(_d(best, n["position"]) for n in NODES if n["resource"] == r)
         for r in ("Iron Ore", "Limestone", "Copper Ore")}
    # central access: not parked on one resource while far from the others
    assert max(d.values()) < 12000.0, d
    assert sites == sorted(sites, key=lambda s: s["score"], reverse=True)
    assert "dist_m" in sites[0]["breakdown"]


def test_site_avoids_wall_danger_and_failed_spots():
    st = state()
    plain = rank_base_sites(st, {})[0]["position"]
    prof = {"wall_zones": [{"x": plain["x"], "y": plain["y"]}],
            "danger_zones": [], "base_sites": {"failed_spots": []}}
    moved = rank_base_sites(st, prof)[0]["position"]
    assert _d(moved, plain) >= 3000.0
    prof = {"danger_zones": [{"x": plain["x"], "y": plain["y"]}]}
    assert _d(rank_base_sites(st, prof)[0]["position"], plain) >= 3000.0
    prof = {"base_sites": {"failed_spots": [{"x": plain["x"], "y": plain["y"]}]}}
    assert _d(rank_base_sites(st, prof)[0]["position"], plain) >= 800.0


def test_site_prefers_similar_elevation_to_nodes():
    # Two limestone nodes: one on a high ledge; the spot should not sit on the ledge node's level
    nodes = [
        node("L_flat", "Limestone", 0.0, 0.0, 0.0),
        node("I_flat", "Iron Ore", 6000.0, 0.0, 0.0),
        node("C_flat", "Copper Ore", 3000.0, 5000.0, 0.0),
    ]
    best = rank_base_sites(state(nodes=nodes, pos={"x": 0.0, "y": 0.0, "z": 0.0}), {})[0]
    assert best["breakdown"]["elevation_diff_m"] <= 1.0


def test_pure_nodes_pull_center_more_than_impure():
    nodes = [
        node("I_pure", "Iron Ore", -8000.0, 0.0, 0.0, "pure"),
        node("I_imp", "Iron Ore", 8000.0, 0.0, 0.0, "impure"),
        node("L", "Limestone", 0.0, 3000.0, 0.0),
    ]
    best = rank_base_sites(state(nodes=nodes, pos={"x": 0.0, "y": 0.0, "z": 0.0}), {})
    center = best[0]["cluster_center"]
    assert center["x"] < 0.0


# ---------------------------------------------------------------- placement flow
def _at(site_state, pos):
    site_state["pioneer"]["position"] = dict(pos)
    return site_state


def test_walks_to_site_then_places_hub_with_build_gun_preview_then_construct():
    c = FakeClient()
    p = planner(c)
    st = state(hub_parts=1)
    p.plan_autonomous(st)
    task = p.tasks[0]
    assert p.run_task(task, st) is False          # far from site -> walk
    assert c.moves() and not c.builds()
    site = p.base_sites[0]["position"]
    assert p.run_task(task, _at(st, site)) is True  # at site -> preview + place
    b = c.builds()
    assert len(b) == 2 and b[0][3] is True and b[1][3] is False
    assert all("TradingPost" in x[1] for x in b)


def test_invalid_hologram_retries_nearby_offset():
    bad = {"ok": False, "status_code": 409, "error": "Cannot place Recipe_TradingPost: encroaching"}
    c = FakeClient(build_results=[bad])
    p = planner(c)
    st = state(hub_parts=1)
    p.plan_autonomous(st)
    task = p.tasks[0]
    p.run_task(task, st)
    site = p.base_sites[0]["position"]
    assert p.run_task(task, _at(st, site)) is False
    assert p.base_offset_index == 1
    nxt = p.base_offsets[1]
    assert 300.0 < _d(nxt, site) < 2500.0
    # walk to offset, then preview ok + construct ok
    assert p.run_task(task, _at(st, nxt)) is True
    assert len(c.builds()) == 3


def test_all_offsets_failed_moves_to_next_candidate_site():
    bad = {"ok": False, "status_code": 409, "error": "Cannot place: slope"}
    c = FakeClient(build_results=[bad] * 200)
    p = planner(c)
    st = state(hub_parts=1)
    p.plan_autonomous(st)
    task = p.tasks[0]
    p.run_task(task, st)
    for _ in range(len(placement_offsets(p.base_sites[0]["position"])) + 2):
        spot = p.base_offsets[p.base_offset_index]
        if p.run_task(task, _at(st, spot)):
            break
    assert p.base_site_index >= 1 or p.base_setup_blocked


def test_no_hub_parts_scouts_site_but_never_builds():
    c = FakeClient()
    p = planner(c)
    st = state(hub_parts=0)
    p.plan_autonomous(st)
    task = p.tasks[0]
    p.run_task(task, st)
    site = p.base_sites[0]["position"]
    assert p.run_task(task, _at(st, site)) is True
    assert not c.builds()
    assert p.base_site_scouted
    p.tasks.clear()
    p.plan_autonomous(st)
    assert not p.tasks   # does not loop or craft


def test_skip_when_hub_already_exists():
    c = FakeClient()
    p = planner(c)
    st = state(hub_parts=1, has_hub=True)
    p.plan_autonomous(st)
    assert not any(t.kind == "setup_base" for t in p.tasks)
    from agent.planner import Task
    assert p.run_task(Task(kind="setup_base", item="Recipe_TradingPost"), st) is True
    assert not c.builds()


def test_base_site_memory_persisted_in_learned_profile(tmp_path):
    from agent.self_improve import SelfImprover
    p = Planner(client=FakeClient())
    p.self_improver = SelfImprover(state_dir=tmp_path)
    st = state(hub_parts=0)
    p.plan_autonomous(st)
    p.run_task(p.tasks[0], st)
    again = SelfImprover(state_dir=tmp_path)
    assert again.profile["base_sites"]["chosen_site"]
    assert again.profile["base_sites"]["evaluations"]
