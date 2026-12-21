"""Tests for the offline per-run self-improvement pass (agent/self_improve.py)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from agent.mining_config import IRON_ORE_PER_NODE, MAX_ORE_PER_NODE, MIN_ORE_PER_NODE
from agent.ore_access import OreAccessScanner
from agent.planner import Planner, Task
from agent.self_improve import (
    LESSONS_NAME,
    PARAM_BOUNDS,
    PROFILE_NAME,
    RunTelemetry,
    SelfImprover,
    clamp_params,
)


def _node(nid: str, res: str = "Iron Ore", dist: float = 300.0) -> dict:
    return {
        "id": nid,
        "resource": res,
        "distance": dist,
        "position": {"x": -61800.0, "y": 194600.0, "z": -1900.0},
        "purity": "normal",
        "occupied": False,
    }


def _state(t: float, iron: int = 0, mining: bool = False, node_id: str = "",
           move: str = "idle", paused: bool = False, nodes: list[dict] | None = None) -> dict:
    return {
        "ok": True,
        "game_time_seconds": t,
        "autopilot_paused": paused,
        "is_mining": mining,
        "mining_node_id": node_id,
        "movement": {"status": move, "has_target": False},
        "pioneer": {
            "position": {"x": -61814.0, "y": 194374.0, "z": -1895.0},
            "health": 100,
            "inventory": [{"item": "Iron Ore", "amount": iron}] if iron else [],
        },
        "resource_nodes": nodes if nodes is not None else [_node("BP_ResourceDeposit881_4", dist=280.0),
                                                           _node("BP_ResourceNode580", dist=305.0)],
        "commands": [],
    }


class _FakeClient:
    def __init__(self, states: list[dict]):
        self.states = list(states)
        self.calls: list[tuple] = []

    def get_state(self, peek: bool = False) -> dict:
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def chat(self, msg: str) -> dict:
        self.calls.append(("chat", msg))
        return {"ok": True}

    def move(self, x: float, y: float, z: float, **kw) -> dict:
        self.calls.append(("move", x, y, z))
        return {"ok": True}

    def look(self, x: float, y: float, z: float) -> dict:
        return {"ok": True}

    def mine(self, node_id: str, amount: int) -> dict:
        self.calls.append(("mine", node_id, amount))
        return {"ok": True, "data": {}}

    def input_key(self, key: str, action: str) -> dict:
        return {"ok": True}

    def autopilot(self, action: str) -> dict:
        return {"ok": True}

    def get_collection_target(self) -> dict:
        return {"ok": False}

    def post_collection_target(self, *a, **kw) -> dict:
        return {"ok": False}


def test_telemetry_records_metrics_and_yield():
    t = RunTelemetry()
    t.observe(_state(10.0, iron=0, move="walking", paused=False), "get 400 Iron Ore")
    t.observe(_state(10.0, iron=0, move="cancelled", paused=True), "get 400 Iron Ore")  # stall + cancel + pause
    t.observe(_state(12.0, iron=50, move="stuck", paused=False), "get 400 Iron Ore")    # unpause + stuck
    t.note_node_session("BP_ResourceNode580", "Iron Ore", gained=50, game_seconds=30.0, verdict=None)
    t.note_node_session("BP_ResourceDeposit881_4", "Iron Ore", gained=0, game_seconds=1.0, verdict="depleted")

    s = t.summary()
    assert s["ticks"] == 3
    assert s["game_stalls"] == 1
    assert s["movement_cancellations"] == 1
    assert s["movement_stuck"] == 1
    assert s["pauses"] == 1
    assert s["unpauses"] == 1
    assert s["items_gained_mining"] == {"Iron Ore": 50}
    assert s["node_sessions"]["BP_ResourceNode580"]["yield_per_min"] == 100.0
    assert "BP_ResourceDeposit881_4" in s["depleted_nodes"]
    assert s["zero_gain_nodes"]["BP_ResourceDeposit881_4"] == 1


def test_oscillation_detected_only_on_zero_progress(tmp_path: Path):
    imp = SelfImprover(state_dir=tmp_path)
    for i in range(10):
        lbl = "get 100 Iron Plate" if i % 2 == 0 else "get Iron Ingot"
        imp.observe_tick(_state(100.0 + i * 1.5, iron=250), lbl)
    assert "get 100 Iron Plate <-> get Iron Ingot" in imp.telemetry.oscillations
    entry = imp.finalize("test")
    assert entry is not None
    assert any("oscillation" in b for b in entry["bottlenecks"])
    assert imp.profile["params"]["oscillation_backoff_s"] == 5

    # Inventory changing each flip must NOT be flagged as an oscillation.
    imp2 = SelfImprover(state_dir=tmp_path / "progress")
    for i in range(10):
        lbl = "get 100 Iron Plate" if i % 2 == 0 else "get Iron Ingot"
        imp2.observe_tick(_state(100.0 + i * 1.5, iron=250 + i), lbl)
    assert imp2.telemetry.oscillations == {}


def test_depleted_deposit_and_preferred_node_carry_across_runs(tmp_path: Path):
    # Run 1 learns a depleted deposit and a proven permanent node.
    run1 = SelfImprover(state_dir=tmp_path)
    run1.note_session_open("BP_ResourceDeposit881_4", 10.0)
    run1.note_node_session("BP_ResourceDeposit881_4", "Iron Ore", gained=0, game_time=11.0, verdict="depleted")
    run1.note_session_open("BP_ResourceNode580", 12.0)
    run1.note_node_session("BP_ResourceNode580", "Iron Ore", gained=100, game_time=72.0, verdict=None)
    run1.finalize("done")

    # Run 2 loads the learned profile into a fresh Planner.
    run2 = SelfImprover(state_dir=tmp_path)
    planner = Planner(client=_FakeClient([_state(0.0)]), self_improver=run2)
    assert planner.depleted.is_skipped("BP_ResourceDeposit881_4", 0.0)

    # Even with another permanent node closer by, the proven node ranks first.
    nodes = [_node("BP_ResourceDeposit881_4", dist=200.0),
             _node("BP_ResourceNode999", dist=250.0),
             _node("BP_ResourceNode580", dist=320.0)]
    choice = planner.ore_access.select(_state(0.0, nodes=nodes), "Iron Ore")
    assert choice.node is not None
    assert choice.node["id"] == "BP_ResourceNode580"
    assert any(r["node_id"] == "BP_ResourceDeposit881_4" for r in choice.rejected)


def test_checkpoint_is_idempotent_and_survives_killed_run(tmp_path: Path):
    imp = SelfImprover(state_dir=tmp_path)
    imp.note_session_open("BP_ResourceNode580", 0.0)
    imp.note_node_session("BP_ResourceNode580", "Iron Ore", gained=50, game_time=30.0, verdict=None)
    imp.checkpoint("periodic")
    imp.checkpoint("periodic")
    # Process "dies" without calling finalize(); next run still sees the learned node, without double counting.
    imp2 = SelfImprover(state_dir=tmp_path)
    assert imp2.profile["runs"] == 0
    assert imp2.profile["proven_nodes"]["BP_ResourceNode580"]["gained"] == 50
    assert imp2.profile["proven_nodes"]["BP_ResourceNode580"]["sessions"] == 1


def test_bounded_params_and_safety_invariants(tmp_path: Path):
    clamped = clamp_params({
        "telemetry_interval_ticks": 9999,
        "oscillation_backoff_s": -50,
        "node_cooldown_s": float("nan"),
        "preferred_node_bonus": 99,
        "iron_ore_cap": 99999,  # unknown / safety keys must be ignored
    })
    for name, (_, lo, hi) in PARAM_BOUNDS.items():
        assert lo <= clamped[name] <= hi
    assert "iron_ore_cap" not in clamped
    # Repeated runs with oscillations stay capped at the configured upper bound.
    for _ in range(10):
        imp = SelfImprover(state_dir=tmp_path)
        for i in range(8):
            imp.observe_tick(_state(float(i), iron=10), "A" if i % 2 == 0 else "B")
        imp.finalize("test")
    final = json.loads((tmp_path / PROFILE_NAME).read_text(encoding="utf-8"))
    assert final["params"]["oscillation_backoff_s"] <= PARAM_BOUNDS["oscillation_backoff_s"][2]
    assert len((tmp_path / LESSONS_NAME).read_text(encoding="utf-8").strip().splitlines()) == 10
    # Mining config safety caps remain untouched.
    assert MIN_ORE_PER_NODE == 100 and MAX_ORE_PER_NODE == 200 and IRON_ORE_PER_NODE == 400


def test_corrupt_profile_recovery_and_atomic_write(tmp_path: Path):
    p = tmp_path / PROFILE_NAME
    p.write_text("{not valid json!!!", encoding="utf-8")
    imp = SelfImprover(state_dir=tmp_path, clock=lambda: 1700000000.0)
    assert "unreadable" in imp.load_note
    assert (tmp_path / f"{PROFILE_NAME}.corrupt-1700000000").exists()
    assert imp.profile["runs"] == 0
    imp.finalize("recover")
    reloaded = json.loads(p.read_text(encoding="utf-8"))
    assert reloaded["runs"] == 1
    # No leftover temp files
    assert not [f for f in tmp_path.iterdir() if f.name.endswith(".tmp")]


def test_planner_step_feeds_live_telemetry_and_shutdown_saves(tmp_path: Path):
    states = [
        _state(10.0, iron=0, mining=False),
        _state(11.5, iron=10, mining=True, node_id="BP_ResourceNode580"),
        _state(13.0, iron=50, mining=False),
    ]
    imp = SelfImprover(state_dir=tmp_path)
    planner = Planner(client=_FakeClient(states), self_improver=imp)
    planner.tool_sequence_done = True
    planner.mining_hand_ready = True
    planner.tasks.append(Task(kind="acquire", item="Iron Ore", amount=400, source="auto", label="get 400 Iron Ore"))
    for _ in range(3):
        planner.step()
    entry = planner.finalize_self_improvement("shutdown")
    assert entry is not None
    assert imp.telemetry.ticks == 3
    assert "BP_ResourceNode580" in imp.profile["proven_nodes"]
    assert (tmp_path / PROFILE_NAME).exists()
    assert (tmp_path / LESSONS_NAME).exists()
