
"""Tests for the shared 100-200 hand-mining stack rule, full-inventory stop, planner alignment,
live overlay target sync, and the HUB audit fixes (C1 absolute milestone targets, H2 Screws, H4 failures)."""

from __future__ import annotations

import pytest

from agent.client import PioneerClient
from agent.mining_config import (
    IRON_ORE_PER_NODE,
    MAX_ORE_PER_NODE,
    MIN_ORE_PER_NODE,
    ORE_STACK_SIZE,
    cap_target_to_capacity,
    free_inventory_slots,
    inventory_can_accept_ore,
    max_ore_for,
    parse_collection_target,
    remaining_ore_capacity,
    select_ore_target,
    validate_mining_bounds,
)
from agent.mock_server import MockServer
from agent.objectives import aligned_gather_target, canonical_item, order_objective_costs
from agent.planner import NO_HUB_STOCK_TARGETS, Planner, Task, inventory_counts


@pytest.fixture()
def server():
    srv = MockServer(port=0).start()
    try:
        yield srv
    finally:
        srv.stop()


@pytest.fixture()
def client(server):
    with PioneerClient(server.url) as c:
        yield c


def node(nid, res, x, y=0.0, z=0.0, **kw):
    return {"id": nid, "resource": res, "position": {"x": x, "y": y, "z": z}, "purity": "normal",
            "occupied": False, **kw}


def st(stacks, max_slots=None, free_slots=None, **kw):
    pioneer = {"position": {"x": 0.0, "y": 0.0, "z": 0.0},
               "inventory": [{"item": i, "amount": a} for i, a in stacks]}
    s = {"pioneer": pioneer, **kw}
    if max_slots is not None:
        s["max_slots"] = max_slots
    if free_slots is not None:
        pioneer["free_slots"] = free_slots
    return s


# ------------------------------------------------------------------ config bounds
def test_shared_config_bounds_are_100_to_200_never_1():
    assert ORE_STACK_SIZE == 100
    assert MIN_ORE_PER_NODE == 100
    assert MAX_ORE_PER_NODE == 200
    assert IRON_ORE_PER_NODE == 400
    with pytest.raises(ValueError):
        validate_mining_bounds(1, 200)
    with pytest.raises(ValueError):
        validate_mining_bounds(99, 200)
    validate_mining_bounds(100, 200)


@pytest.mark.parametrize("resource,needed,free,expected", [
    ("Iron Ore", 30, None, 400),      # early Iron ramp (400 cap)
    ("Copper Ore", 20, None, 200),    # early Copper ramp
    ("Limestone", 20, None, 100),     # one stack is plenty
    ("Limestone", 150, None, 800),    # objective needs more than one stack (800 Limestone cap)
    ("Iron Ore", 30, 1, 100),         # only one free slot left
    ("Iron Ore", 30, 0, 100),
    ("Iron Ore", 30, 5, 400),
])
def test_select_ore_target_defaults_within_100_200(resource, needed, free, expected):
    t = select_ore_target(resource, needed, free_slots=free)
    assert t == expected
    assert 100 <= t <= max_ore_for(resource)


def test_live_override_used_exactly_even_below_100():
    assert select_ore_target("Iron Ore", 30, live_override=150) == 150
    assert select_ore_target("Limestone", 20, live_override=40) == 40
    assert select_ore_target("Iron Ore", 30, live_override=0) == 400  # 0 = no override
    assert select_ore_target("Iron Ore", 30, live_override=None) == 400


def test_objectives_and_planner_read_same_shared_config():
    assert aligned_gather_target("Iron Ore", dict(NO_HUB_STOCK_TARGETS)["Iron Ore"]) == 400
    assert aligned_gather_target("Limestone", 20) == 100
    assert aligned_gather_target("Iron Ore", 30, live_override=120) == 120
    assert aligned_gather_target("Iron Plate", 10) == 10  # crafted items unchanged


# ------------------------------------------------------------------ inventory capacity
def test_two_slot_accounting_200_ore_is_two_slots():
    # 24 slots, 22 filled by other items -> 2 free -> 200 ore capacity
    stacks = [("Item%d" % i, 1) for i in range(22)]
    s = st(stacks, max_slots=24)
    assert free_inventory_slots(s) == 2
    assert remaining_ore_capacity(s, "Iron Ore") == 200
    # one free slot -> 100
    s = st(stacks + [("ItemX", 1)], max_slots=24)
    assert free_inventory_slots(s) == 1
    assert remaining_ore_capacity(s, "Iron Ore") == 100
    # partial stack headroom: 60 iron + 1 free slot -> 40 + 100
    s = st(stacks + [("Iron Ore", 60)], max_slots=24)
    assert free_inventory_slots(s) == 1
    assert remaining_ore_capacity(s, "Iron Ore") == 140


def test_full_inventory_detected_and_explicit_fields_preferred():
    full = [("Item%d" % i, 1) for i in range(24)]
    s = st(full)
    assert not inventory_can_accept_ore(s, "Iron Ore")
    # full slots but partial iron stack still has room
    s2 = st(full[:-1] + [("Iron Ore", 70)])
    assert inventory_can_accept_ore(s2, "Iron Ore")
    assert remaining_ore_capacity(s2, "Iron Ore") == 30
    assert not inventory_can_accept_ore(st(full[:-1] + [("Iron Ore", 100)]), "Iron Ore")
    # explicit free_slots beats counting
    assert free_inventory_slots(st(full, free_slots=3)) == 3
    # explicit inventory_slots on pioneer
    s3 = st([("A", 1)])
    s3["pioneer"]["inventory_slots"] = 2
    assert free_inventory_slots(s3) == 1
    # fallback default when nothing reported
    assert free_inventory_slots(st([])) == 24


def test_target_capped_to_remaining_capacity():
    stacks = [("Item%d" % i, 1) for i in range(23)]  # 1 free slot of 24
    s = st(stacks, max_slots=24)
    assert cap_target_to_capacity(200, 0, s, "Iron Ore") == 100


# ------------------------------------------------------------------ planner + mining loop
class MiningSpy:
    def __init__(self, inner):
        self.inner = inner
        self.mine_amounts: list[int] = []
        self.posts: list[dict] = []
        self.overlay_get: dict | None = None

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def mine(self, *a, **kw):
        self.mine_amounts.append(int(kw.get("amount", a[2] if len(a) > 2 else 1)))
        return self.inner.mine(*a, **kw)

    def post_collection_target(self, resource, collected, target, objective_need=None):
        self.posts.append({"resource": resource, "collected": collected, "target": target})
        return {"ok": False, "status_code": 404}

    def get_collection_target(self):
        if self.overlay_get is None:
            return {"ok": False, "status_code": 404}
        return self.overlay_get


def test_onboarding_planner_queues_iron_and_mines_to_stack_target(client):
    planner = Planner(client=client)
    s = {
        "has_hub": False, "onboarding_step": "OS_EquipXenoZapper",
        "pioneer": {"position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    "inventory": [{"item": "Xeno-Zapper", "amount": 1}, {"item": "Limestone", "amount": 75}]},
        "resource_nodes": [node("L", "Limestone", 258.0), node("I", "Iron Ore", 3000.0)],
        "hub": {"placed": False, "active_milestone": "Base Building", "paid_off": False,
                "remaining_cost": [{"item": "Concrete", "amount": 200}], "available_milestones": []},
    }
    planner.plan_autonomous(s)
    task = planner.tasks[0]
    assert task.item == "Iron Ore"
    planner._align_stack_task(task, s, 0)
    assert task.amount == 400  # not the old 30
    assert "400" in planner.decisions.entries[-1]["rationale"]


def test_mining_stops_at_stack_target_and_requests_chunks(server, client):
    spy = MiningSpy(client)
    planner = Planner(client=spy)
    server.world.queue_chat_command("/ai mine 3 iron")
    for _ in range(80):
        planner.step()
        if not planner.tasks and server.world.inventory.get("Iron Ore", 0) >= 400:
            break
    assert server.world.inventory.get("Iron Ore", 0) == 400
    assert spy.mine_amounts and max(spy.mine_amounts) <= 50


def test_full_inventory_stops_mining_before_start_and_planner_moves_on(server, client):
    spy = MiningSpy(client)
    planner = Planner(client=spy)
    server.world.inventory.update({f"Junk{i}": 1 for i in range(24)})
    task = Task(kind="acquire", item="Iron Ore", amount=30, objective_amount=30)
    planner.tasks.append(task)
    s = client.get_state(peek=True)
    assert planner.run_task(task, s) is True
    assert spy.mine_amounts == []
    assert "Iron Ore" in planner.full_inventory_resources
    # planner does not re-queue Iron while it is full
    no_hub = dict(s, has_hub=False, onboarding_step="OS_PickupIronOre")
    planner.tasks.clear()
    planner._plan_no_hub_fallback(no_hub, inventory_counts(no_hub))
    assert not any(t.item == "Iron Ore" for t in planner.tasks)


def test_one_free_slot_caps_target_at_100(server, client):
    spy = MiningSpy(client)
    planner = Planner(client=spy)
    server.world.inventory.update({f"Junk{i}": 1 for i in range(23)})
    server.world.queue_chat_command("/ai mine iron")
    for _ in range(40):
        planner.step()
        if server.world.inventory.get("Iron Ore", 0) >= 100 and not any(
                t.item == "Iron Ore" for t in planner.tasks):
            break
    assert server.world.inventory.get("Iron Ore", 0) == 100


def test_full_inventory_while_continuing_stops(server, client):
    spy = MiningSpy(client)
    planner = Planner(client=spy)
    task = Task(kind="acquire", item="Iron Ore", amount=20, objective_amount=20)
    planner.tasks.append(task)
    server.world.inventory["Iron Ore"] = 40
    s = client.get_state(peek=True)
    assert planner.run_task(task, s) is False  # mining toward 100
    # inventory fills up mid-task
    # 23 junk stacks + the full Iron Ore stack = 24 occupied slots, no partial room
    server.world.inventory["Iron Ore"] = 100
    server.world.inventory.update({f"Junk{i}": 1 for i in range(23)})
    s = client.get_state(peek=True)
    before = len(spy.mine_amounts)
    assert planner.run_task(task, s) is True
    assert len(spy.mine_amounts) == before
    assert "Iron Ore" in planner.full_inventory_resources


# ------------------------------------------------------------------ live overlay sync
def test_overlay_state_field_user_edit_changes_target_next_tick(server, client):
    planner = Planner(client=client)
    task = Task(kind="acquire", item="Iron Ore", amount=30, objective_amount=30)
    s = client.get_state(peek=True)
    planner._align_stack_task(task, s, 0)
    assert task.amount == 400
    planner.sync_collection_target(dict(s, collection_target={"target": 150, "user_edited": True}))
    assert planner.live_collection_override == 150
    planner._align_stack_task(task, s, 0)
    assert task.amount == 150
    planner.sync_collection_target(dict(s, collection_target={"target": 60, "source": "overlay"}))
    planner._align_stack_task(task, s, 0)
    assert task.amount == 60  # Sora's exact value, even below 100


def test_overlay_get_endpoint_change_detected_without_flag(server, client):
    spy = MiningSpy(client)
    planner = Planner(client=spy)
    s = client.get_state(peek=True)
    planner._last_pushed_collection = ("Iron Ore", 10, 200)
    spy.overlay_get = {"ok": True, "data": {"target": 200}}
    planner.sync_collection_target(s)
    assert planner.live_collection_override is None  # echo of our own push
    spy.overlay_get = {"ok": True, "data": {"target": 175}}
    planner.sync_collection_target(s)
    assert planner.live_collection_override == 175


def test_overlay_404_falls_back_cleanly_and_push_reports_progress(server, client):
    spy = MiningSpy(client)
    planner = Planner(client=spy)
    s = client.get_state(peek=True)
    planner.sync_collection_target(s)  # mock server has no /api/collection_target -> 404
    assert planner.collection_target_endpoint_missing
    assert planner.live_collection_override is None
    planner.push_collection_status("Iron Ore", 12, 200, 30)
    assert planner.active_collection == {"resource": "Iron Ore", "collected": 12, "target": 200,
                                         "objective_need": 30}
    assert len(spy.posts) == 1
    planner.push_collection_status("Iron Ore", 20, 200, 30)
    assert len(spy.posts) == 1  # endpoint marked missing, no more posts


def test_real_client_collection_target_404_is_not_an_exception(client):
    r = client.get_collection_target()
    assert r["status_code"] == 404
    r = client.post_collection_target("Iron Ore", 0, 200)
    assert r["status_code"] == 404


def test_parse_collection_target_shapes():
    assert parse_collection_target(150)["target"] == 150
    assert parse_collection_target({"collection_target": {"target": 120, "user_edited": True}})["user_edited"] is True
    assert parse_collection_target({"ok": True, "data": {"target": 90}})["target"] == 90
    assert parse_collection_target(None) is None


# ------------------------------------------------------------------ HUB audit fixes
def test_c1_milestone_targets_are_absolute_and_do_not_loop_without_hub(client):
    planner = Planner(client=client)
    s = {
        "has_hub": False, "onboarding_step": "OS_BuildHub",
        "pioneer": {"position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    "inventory": [{"item": "Iron Ore", "amount": 200}, {"item": "Iron Plate", "amount": 25}]},
        "resource_nodes": [node("I", "Iron Ore", 500.0)],
        "hub": {"placed": False, "active_milestone": "Base Building", "paid_off": False,
                "remaining_cost": [{"item": "Iron Plate", "amount": 75}], "available_milestones": []},
        "available_recipes": ["Recipe_IngotIron", "Recipe_IronPlate", "Recipe_IronRod"],
    }
    s["has_hub"] = True  # milestone crafting applies once the HUB is placed (before it: base setup)
    s["hub"]["placed"] = True
    planner.plan_autonomous(s)
    acq = [t for t in planner.tasks if t.kind == "acquire" and t.item == "Iron Plate"]
    # 25 held, cost 75 -> 50 still needed -> absolute target 75 (the old min(need, 20) = 20 was
    # already <= 25 held, so the task finished instantly and looped forever)
    assert acq and acq[0].amount == 75
    assert planner.run_task(acq[0], s) is False  # not instantly "done"


def test_h2_screws_name_matches_recipe_and_inventory():
    assert canonical_item("Screws") == "Screw"
    s = {"pioneer": {"inventory": [{"item": "Screws", "amount": 40}]}}
    assert inventory_counts(s)["Screw"] == 40
    ordered = order_objective_costs([{"item": "Screws", "amount": 100}, {"item": "Concrete", "amount": 5}])
    assert [c["item"] for c in ordered] == ["Screw", "Concrete"]


def test_h2_milestone_needing_screws_is_craftable(client):
    planner = Planner(client=client)
    s = {"pioneer": {"inventory": []}, "available_recipes": ["Recipe_Screw", "Recipe_IronRod", "Recipe_IngotIron"]}
    assert planner._can_acquire("Screws", s)
    planner._enqueue_acquire("Screws", 20, "auto")
    task = planner.tasks[0]
    assert task.item == "Screw"
    planner.run_task(task, dict(s, pioneer={"position": {"x": 0, "y": 0, "z": 0}, "inventory": []}))
    assert not any("don't know how to get Screws" in m for m in planner.log)


class FailingHub:
    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def milestone(self, action, name=None):
        return {"ok": False, "error": "terminal busy", "status_code": 500}

    def build(self, *a, **kw):
        return {"ok": False, "error": "cannot build", "status_code": 500}

    def dismantle(self, *a, **kw):
        return {"ok": False, "error": "cannot dismantle", "status_code": 500}


@pytest.mark.parametrize("task", [
    Task(kind="milestone", item="pay"),
    Task(kind="milestone", item="launch"),
    Task(kind="milestone", item="select:Base Building"),
    Task(kind="build", item="Recipe_TradingPost"),
    Task(kind="dismantle", item="Craft Bench"),
    Task(kind="dismantle_pod", item="BP_DropPod_1"),
])
def test_h4_failed_hub_actions_are_not_marked_done(client, task):
    planner = Planner(client=FailingHub(client))
    s = {"has_hub": True, "hub": {"placed": True},
         "pioneer": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "inventory": []}}
    assert planner.run_task(task, s) is False
    results = [planner.run_task(task, s) for _ in range(4)]
    assert results[-1] is True  # given up after HUB_ACTION_MAX_FAILURES, logged
    assert any("couldn't" in m for m in planner.log)
