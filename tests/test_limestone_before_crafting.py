"""Sora 2026-12-19: after Iron Ore hits 400, collect Limestone next (up to 800) before crafting."""

from __future__ import annotations

from agent.mining_config import (
    IRON_ORE_PER_NODE,
    LIMESTONE_PER_NODE,
    MAX_ORE_PER_NODE,
    cap_target_to_capacity,
    max_ore_for,
    select_ore_target,
)
from agent.planner import LIMESTONE_BEFORE_CRAFTING_TARGET, Planner, inventory_counts


class FakeClient:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def any_call(*a, **kw):
            self.calls.append((name, kw))
            return {"ok": True}
        return any_call


def node(nid, res, dist, z=0.0):
    return {"id": nid, "resource": res, "distance": dist, "position": {"x": dist, "y": 0.0, "z": z},
            "purity": "normal", "occupied": False}


def live_state(iron, limestone=60, nodes=None, step="OS_DismantleDropPod"):
    inv = [{"item": "Xeno-Zapper", "amount": 1}, {"item": "Limestone", "amount": limestone}]
    inv += [{"item": "Iron Ore", "amount": 100} for _ in range(iron // 100)]
    if iron % 100:
        inv.append({"item": "Iron Ore", "amount": iron % 100})
    if nodes is None:
        nodes = [node("BP_ResourceNode580", "Iron Ore", 306.0),
                 node("BP_ResourceDeposit888_7", "Limestone", 25573.0),
                 node("BP_ResourceNode575", "Limestone", 21302.0)]
    return {
        "ok": True, "has_hub": False, "onboarding_step": step, "is_mining": False,
        "movement": {"status": "cancelled", "has_target": False},
        "pioneer": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "health": 100, "inventory": inv},
        "resource_nodes": nodes,
        "hub": {"placed": False, "active_milestone": "Base Building", "paid_off": False,
                "remaining_cost": [{"item": "Concrete", "amount": 200}, {"item": "Iron Plate", "amount": 100},
                                   {"item": "Iron Rod", "amount": 100}],
                "available_milestones": []},
        "available_recipes": ["Recipe_IngotIron", "Recipe_IronPlate", "Recipe_IronRod", "Recipe_TradingPost"],
        "buildings": [],
    }


def plan(state):
    p = Planner(client=FakeClient())
    p.plan_autonomous(state)
    return p


def test_targets_iron_400_then_limestone_800():
    assert IRON_ORE_PER_NODE == 400
    assert LIMESTONE_PER_NODE == 800
    assert max_ore_for("Limestone") == 800
    assert max_ore_for("Copper Ore") == 200 == MAX_ORE_PER_NODE
    assert max_ore_for("Iron Ore") == 400
    assert LIMESTONE_BEFORE_CRAFTING_TARGET == 800 == LIMESTONE_PER_NODE
    assert select_ore_target("Limestone", LIMESTONE_BEFORE_CRAFTING_TARGET) == 800


def test_below_400_iron_still_comes_first():
    p = plan(live_state(328))
    assert p.tasks[0].item == "Iron Ore"


def test_at_400_iron_limestone_is_next_not_crafting():
    s = live_state(400)
    assert inventory_counts(s)["Iron Ore"] == 400
    p = plan(s)
    t = p.tasks[0]
    assert t.kind == "acquire" and t.item == "Limestone", t.label
    assert t.amount == 800
    d = p.decisions.entries[-1]
    assert "Limestone" in d["rule"] and d.get("node_id", "BP_ResourceNode575") == "BP_ResourceNode575"


def test_limestone_chosen_is_permanent_node_not_surface_deposit():
    p = Planner(client=FakeClient())
    s = live_state(400, nodes=[node("BP_ResourceNode580", "Iron Ore", 306.0),
                               node("BP_ResourceDeposit888_7", "Limestone", 5000.0),
                               node("BP_ResourceNode575", "Limestone", 21302.0)])
    assert p._limestone_gather_node(s)["id"] == "BP_ResourceNode575"


def test_limestone_between_60_and_800_keeps_gathering_limestone():
    for lime in (60, 100, 150, 199, 200, 400, 600, 799):
        p = plan(live_state(400, limestone=lime))
        assert p.tasks[0].item == "Limestone", (lime, p.tasks[0].label)


def test_after_limestone_800_base_setup_not_crafting():
    # Sora 2026-12-19: "find a good place to set up a base. not a crafter."
    p = plan(live_state(400, limestone=800))
    assert p.tasks[0].kind == "setup_base", p.tasks[0].label


def test_no_reachable_limestone_node_falls_through_to_crafting():
    p = plan(live_state(400, nodes=[node("BP_ResourceNode580", "Iron Ore", 306.0)]))
    assert p.tasks[0].item != "Limestone"
    p2 = plan(live_state(400, nodes=[node("BP_ResourceNode580", "Iron Ore", 306.0),
                                     node("BP_ResourceDeposit888_7", "Limestone", 5000.0)]))
    assert p2.tasks[0].item != "Limestone"


def test_full_inventory_for_limestone_moves_on():
    p = Planner(client=FakeClient())
    p.full_inventory_resources.add("Limestone")
    s = live_state(400)
    # Fill every slot: 60 Limestone has no partial-stack room problem? 60 leaves room in its stack,
    # so fill that partial stack too (Limestone 100) and occupy all remaining slots.
    s["pioneer"]["inventory"] = [x if x["item"] != "Limestone" else {"item": "Limestone", "amount": 100}
                                  for x in s["pioneer"]["inventory"]]
    s["pioneer"]["inventory"] += [{"item": "Junk%d" % i, "amount": 1} for i in range(18)]
    s["max_slots"] = 24
    p.plan_autonomous(s)
    assert p.tasks[0].item != "Limestone"


def test_limestone_stack_task_targets_800():
    from agent.planner import Task
    p = Planner(client=FakeClient())
    p.tool_sequence_done = True
    p.mining_hand_ready = True
    s = live_state(400)
    p.plan_autonomous(s)
    t = p.tasks[0]
    assert t.item == "Limestone"
    p._align_stack_task(t, s, 60)
    assert t.amount == 800


def test_free_slot_safety_stop_caps_limestone_below_800():
    # Inventory nearly full: Zapper + 2 Limestone stacks + 4 Iron stacks + 16 junk = 23 of 24 slots,
    # so only 1 more slot (100 Limestone) fits: the target stops at 200 + 100 = 300, below 800.
    s = live_state(400, limestone=200)
    s["pioneer"]["inventory"] += [{"item": "Junk%d" % i, "amount": 1} for i in range(16)]
    s["max_slots"] = 24
    assert cap_target_to_capacity(800, 200, s, "Limestone") == 300
    # Completely full (no free slots, full stacks): target stays at what is already held.
    s["pioneer"]["inventory"] += [{"item": "JunkF%d" % i, "amount": 1} for i in range(2)]
    assert cap_target_to_capacity(800, 200, s, "Limestone") == 200
