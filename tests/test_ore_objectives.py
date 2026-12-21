"""Tests for reachable ore-node mining, Iron > Copper > Limestone priority, HUB/onboarding objectives,
the real Resource Scanner ping, and structured decision logging."""

from __future__ import annotations

import pytest

from agent.client import PioneerClient
from agent.mock_server import MockServer
from agent.objectives import ONBOARDING_ACTIONS, ObjectiveSnapshot, order_objective_costs
from agent.ore_access import MINING_GOAL_STACK, OreAccessScanner
from agent.planner import Planner, Task
from agent.scanner_ping import ScannerPing, detect_scanner_key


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


class Recorder:
    """Wraps a PioneerClient and records physical calls in order."""

    def __init__(self, inner):
        self.inner = inner
        self.calls: list[tuple[str, dict]] = []

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if name in ("move", "mine", "look", "build", "dismantle", "craft", "milestone"):
            def wrapped(*a, **kw):
                self.calls.append((name, {"args": a, **kw}))
                return attr(*a, **kw)
            return wrapped
        return attr


def node(nid, res, x, y=0.0, z=0.0, **kw):
    return {"id": nid, "resource": res, "position": {"x": x, "y": y, "z": z}, "purity": "normal",
            "occupied": False, **kw}


def state_with(nodes, pos=None):
    return {"pioneer": {"position": pos or {"x": 0.0, "y": 0.0, "z": 0.0}, "inventory": []},
            "resource_nodes": nodes}


# ------------------------------------------------------------------ node access
def test_free_choice_orders_iron_then_copper_then_limestone_last_resort():
    sc = OreAccessScanner()
    lime = node("L", "Limestone", 300.0)      # closest
    copper = node("C", "Copper Ore", 2000.0)
    iron = node("I", "Iron Ore", 9000.0)      # farthest
    assert sc.select(state_with([lime, copper, iron])).node["id"] == "I"
    assert sc.select(state_with([lime, copper])).node["id"] == "C"
    last = sc.select(state_with([lime]))
    assert last.node["id"] == "L" and "last resort" in last.reason
    assert sc.preferred_resource_order(["Limestone", "Copper Ore", "Iron Ore"]) == ["Iron Ore", "Copper Ore", "Limestone"]


def test_limestone_last_resort_when_iron_and_copper_unreachable():
    sc = OreAccessScanner()
    iron = node("I", "Iron Ore", 1000.0, occupied=True)
    copper = node("C", "Copper Ore", 1500.0)
    lime = node("L", "Limestone", 5000.0)
    sc.mark_unreachable("C", "movement stuck")
    choice = sc.select(state_with([iron, copper, lime]))
    assert choice.node["id"] == "L"
    reasons = {r["node_id"]: r["reason"] for r in choice.rejected}
    assert "occupied" in reasons["I"] and "unreachable" in reasons["C"]


def test_specific_objective_resource_is_honoured_over_priority():
    # An objective that needs Limestone (Concrete) may mine Limestone even though Iron exists.
    sc = OreAccessScanner()
    choice = sc.select(state_with([node("I", "Iron Ore", 500.0), node("L", "Limestone", 800.0)]), "Limestone")
    assert choice.node["id"] == "L"


def test_skips_occupied_blocked_unreachable_and_cliff_nodes_and_prefers_clean_approach():
    sc = OreAccessScanner()
    nodes = [
        node("occ", "Iron Ore", 400.0, occupied=True),
        node("blocked", "Iron Ore", 500.0, blocked=True),
        node("flag", "Iron Ore", 600.0, reachable=False),
        node("cliff", "Iron Ore", 100.0, z=3000.0),          # ledge right above the pioneer
        node("far_clean", "Iron Ore", 4000.0),
        node("remembered", "Iron Ore", 700.0),
    ]
    sc.mark_unreachable("remembered", "stuck")
    choice = sc.select(state_with(nodes), "Iron Ore")
    assert choice.node["id"] == "far_clean"
    assert {r["node_id"] for r in choice.rejected} == {"occ", "blocked", "flag", "cliff", "remembered"}
    # elevation far away is not a cliff: a distant node lower down stays selectable
    assert sc.select(state_with([node("deep", "Iron Ore", 20000.0, z=-3000.0)]), "Iron Ore").node["id"] == "deep"


def test_mining_goal_stack_has_no_miner_building_step():
    assert MINING_GOAL_STACK == ("ping_resource_scanner", "scan_reachable_ore_node",
                                 "walk_to_mining_position", "chisel_mine")
    assert not any("miner" in s for s in MINING_GOAL_STACK)


# ------------------------------------------------------------------ scanner ping
def test_scanner_key_defaults_to_v_without_config_binding(tmp_path, monkeypatch):
    monkeypatch.delenv("PIONEER_SCANNER_KEY", raising=False)
    (tmp_path / "GameUserSettings.ini").write_text("[x]\nmIntValues=()\n", encoding="utf-8")
    key, evidence = detect_scanner_key(tmp_path)
    assert key == "V" and "default" in evidence
    (tmp_path / "Input.ini").write_text('ActionMappings=(ActionName="ResourceScanner",Key=B)\n', encoding="utf-8")
    assert detect_scanner_key(tmp_path)[0] == "B"
    monkeypatch.setenv("PIONEER_SCANNER_KEY", "b")
    assert detect_scanner_key(tmp_path)[0] == "B"


def test_scanner_ping_cooldown_prevents_spam():
    sent = []
    now = [0.0]
    sp = ScannerPing(key="V", cooldown_s=20.0, sender=lambda k: (sent.append(k) or True, "fake"), clock=lambda: now[0])
    assert sp.ping()["sent"] is True
    now[0] = 5.0
    assert sp.ping()["status"] == "cooldown"
    now[0] = 25.0
    assert sp.ping()["sent"] is True
    assert sent == ["V", "V"]


def test_node_finding_pings_real_scanner_before_selecting_and_mining(server, client):
    events: list[str] = []
    rec = Recorder(client)
    planner = Planner(client=rec)
    planner.scanner_ping = ScannerPing(key="V", cooldown_s=0.0,
                                       sender=lambda k: (events.append("ping:" + k) or True, "fake"))
    orig_select = planner.ore_access.select

    def spy_select(*a, **kw):
        events.append("select")
        return orig_select(*a, **kw)
    planner.ore_access.select = spy_select

    server.world.queue_chat_command("/ai mine 3 iron")
    for _ in range(40):
        planner.step()
        if server.world.inventory.get("Iron Ore", 0) >= 3:
            break
    assert server.world.inventory.get("Iron Ore", 0) >= 3
    assert events[0] == "ping:V" and events[1] == "select"
    names = [c[0] for c in rec.calls]
    assert "mine" in names and names.index("move") < names.index("mine")
    # phases in order: ping -> scan -> walk -> chisel
    trace = planner.mining_trace
    assert trace[:4] == ["ping_resource_scanner", "scan_reachable_ore_node", "walk_to_mining_position", "chisel_mine"]
    # no miner building was placed
    assert not any(c[0] == "build" for c in rec.calls)
    assert not any("miner" in str(t.kind) or "Miner" in str(t.item) for t in planner.tasks)


def test_mining_skips_occupied_and_stuck_nodes_and_switches(server, client):
    server.world.nodes = [
        {"id": "Iron_Occupied", "resource": "Iron Ore", "position": {"x": 600.0, "y": 0.0, "z": 0.0},
         "purity": "pure", "occupied": True},
        {"id": "Iron_Stuck", "resource": "Iron Ore", "position": {"x": 1200.0, "y": 0.0, "z": 0.0}, "purity": "normal"},
        {"id": "Iron_Good", "resource": "Iron Ore", "position": {"x": 0.0, "y": 1500.0, "z": 0.0}, "purity": "normal"},
    ]
    planner = Planner(client=client)
    task = Task(kind="acquire", item="Iron Ore", amount=3)
    st = client.get_state(peek=True)
    planner._mine_raw_resource(task, st, 3)
    assert planner._mining_target_id == "Iron_Stuck"
    # simulate the movement controller reporting stuck while walking to Iron_Stuck
    st = client.get_state(peek=True)
    st["movement"] = {"status": "stuck", "has_target": False}
    planner._mine_raw_resource(task, st, 3)
    assert "Iron_Stuck" in planner.ore_access.unreachable
    assert planner._mining_target_id == "Iron_Good"
    # stale stuck status must not blame the new node
    planner._mine_raw_resource(task, st, 3)
    assert "Iron_Good" not in planner.ore_access.unreachable


# ------------------------------------------------------------------ objectives
def live_like_no_hub_state():
    return {
        "has_hub": False,
        "onboarding_step": "OS_EquipXenoZapper",
        "pioneer": {"position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    "inventory": [{"item": "Xeno-Zapper", "amount": 1}, {"item": "Limestone", "amount": 60}]},
        "resource_nodes": [node("L", "Limestone", 258.0), node("I", "Iron Ore", 21000.0)],
        "hub": {"placed": False, "active_milestone": "Base Building", "paid_off": False,
                "remaining_cost": [{"item": "Concrete", "amount": 200}, {"item": "Iron Plate", "amount": 100},
                                   {"item": "Iron Rod", "amount": 100}],
                "available_milestones": []},
        "available_recipes": ["Recipe_IngotIron", "Recipe_IronPlate", "Recipe_IronRod", "Recipe_TradingPost"],
    }


def test_live_like_state_pursues_iron_not_nearby_limestone(client):
    planner = Planner(client=client)
    planner.plan_autonomous(live_like_no_hub_state())
    assert planner.tasks[0].item == "Iron Ore"
    d = planner.decisions.entries[-1]
    assert d["rule"].startswith("P2") and d["objectives"]["onboarding_step"] == "OS_EquipXenoZapper"


def test_active_milestone_ranks_above_general_gathering_and_orders_iron_before_concrete(server, client):
    planner = Planner(client=client)
    server.world.active = "Base Building"
    server.world.nodes.append({"id": "Node_Limestone_close", "resource": "Limestone",
                               "position": {"x": 300.0, "y": 0.0, "z": 0.0}, "purity": "pure"})
    planner.step()
    first = planner.tasks[0]
    assert first.kind == "acquire"
    # the craft chain pushes the ingredient to the front: Iron Ingot for Iron Plate/Rod (Iron-derived), never Limestone
    assert first.item in ("Iron Plate", "Iron Rod", "Iron Ingot", "Iron Ore")
    rules = [e["rule"] for e in planner.decisions.entries]
    assert any(r.startswith("P3") for r in rules)
    assert not any(r.startswith("P6") for r in rules)


def test_general_gathering_only_when_no_objective_and_prefers_iron(client):
    planner = Planner(client=client)
    st = {
        "has_hub": True,
        "onboarding_step": "completed",
        "pioneer": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "inventory": []},
        "resource_nodes": [node("L", "Limestone", 200.0), node("C", "Copper Ore", 900.0), node("I", "Iron Ore", 3000.0)],
        "hub": {"placed": True, "active_milestone": None, "remaining_cost": [], "available_milestones": []},
    }
    planner.plan_autonomous(st)
    assert planner.tasks[0].item == "Iron Ore"
    assert planner.decisions.entries[-1]["rule"].startswith("P6")


def test_objective_cost_dependency_order():
    costs = [{"item": "Concrete", "amount": 200}, {"item": "Wire", "amount": 10},
             {"item": "Iron Rod", "amount": 100}, {"item": "Iron Plate", "amount": 0}]
    assert [c["item"] for c in order_objective_costs(costs)] == ["Iron Rod", "Wire", "Concrete"]


def test_every_real_onboarding_step_is_mapped():
    real_steps = ["OS_PlanetFall", "OS_Landed", "OS_DismantleDropPod", "OS_EquipXenoZapper", "OS_PickupIronOre",
                  "OS_BuildHub", "OS_HubUpgrade1", "OS_HubUpgrade2", "OS_HubUpgrade3", "OS_HubUpgrade4",
                  "OS_HubUpgrade5", "OS_HubUpgrade6", "OS_OnboardingComplete"]
    for s in real_steps:
        assert s in ONBOARDING_ACTIONS
    assert ONBOARDING_ACTIONS["OS_DismantleDropPod"][1] == "dismantle_drop_pod"
    assert ONBOARDING_ACTIONS["OS_PickupIronOre"][1] == "mine_iron"
    assert ONBOARDING_ACTIONS["OS_BuildHub"][1] == "place_hub"
    snap = ObjectiveSnapshot.from_state(live_like_no_hub_state())
    assert snap.onboarding_action == "equip_xeno_zapper" and snap.active_milestone == "Base Building"


def test_onboarding_drop_pod_and_hub_parts_mapping(client):
    planner = Planner(client=client)
    st = live_like_no_hub_state()
    st["onboarding_step"] = "OS_DismantleDropPod"
    st["buildings"] = [{"id": "BP_DropPod_1", "type": "BP_DropPod_C", "position": {"x": 500.0, "y": 0.0, "z": 0.0}}]
    planner.plan_autonomous(st)
    assert planner.tasks[0].kind == "dismantle_pod"

    planner2 = Planner(client=client)
    st2 = live_like_no_hub_state()
    st2["onboarding_step"] = "OS_BuildHub"
    st2["pioneer"]["inventory"].append({"item": "HUB Parts", "amount": 1})
    planner2.plan_autonomous(st2)
    # Before the pre-crafting mining targets (Iron 400, Limestone 800) mining comes first.
    assert planner2.tasks[0].kind == "acquire" and planner2.tasks[0].item == "Iron Ore"
    planner3 = Planner(client=client)
    st3 = live_like_no_hub_state()
    st3["onboarding_step"] = "OS_BuildHub"
    st3["pioneer"]["inventory"] += [{"item": "Iron Ore", "amount": 100} for _ in range(4)]
    st3["pioneer"]["inventory"] += [{"item": "Limestone", "amount": 100} for _ in range(8)]
    st3["pioneer"]["inventory"].append({"item": "HUB Parts", "amount": 1})
    planner3.plan_autonomous(st3)
    assert planner3.tasks[0].kind == "setup_base" and "TradingPost" in planner3.tasks[0].item


def test_paid_off_milestone_launches_before_gathering(client):
    planner = Planner(client=client)
    st = {
        "has_hub": True, "onboarding_step": "completed",
        "pioneer": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "inventory": []},
        "resource_nodes": [node("I", "Iron Ore", 1000.0)],
        "hub": {"placed": True, "active_milestone": "Base Building", "paid_off": True, "remaining_cost": [],
                "available_milestones": []},
    }
    planner.plan_autonomous(st)
    assert planner.tasks[0].kind == "milestone" and planner.tasks[0].item == "launch"


def test_decision_log_records_rationale_without_duplicate_spam(client):
    planner = Planner(client=client)
    st = live_like_no_hub_state()
    planner.plan_autonomous(st)
    n = len(planner.decisions.entries)
    planner.tasks.clear()
    planner.plan_autonomous(st)
    assert len(planner.decisions.entries) == n
    e = planner.decisions.entries[-1]
    assert {"rule", "goal", "rationale", "objectives"} <= set(e)
