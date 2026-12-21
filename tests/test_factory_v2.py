"""Comprehensive tests for Pioneer Autopilot v2: Autonomous Factory Designer & Builder."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest

from agent import cli
from agent.build_executor import FactoryBuildExecutor, check_materials
from agent.client import PioneerClient
from agent.factory_planner import (
    BASELINE_BUILDABLES,
    RecipeCatalog,
    plan_factory,
)
from agent.layout_engine import (
    GRID_SIZE_CM,
    MAX_WIRE_LENGTH_CM,
    design_facility,
    validate_blueprint,
)
from agent.mock_server import MockServer


# ---------------------------------------------------------------------------
# 1. Production Chain & Ratio Solver Tests
# ---------------------------------------------------------------------------

def test_plan_iron_plates_exact_ratios() -> None:
    plan = plan_factory("Iron Plate", 40.0, max_belt_tier=1, miner_tier=1, node_purity="normal")
    assert plan.target_item == "Iron Plate"
    assert plan.target_rate_per_min == 40.0
    # 40 plates/min = 2 Constructors (20/min each), needs 60 Iron Ingot/min = 2 Smelters (30/min each),
    # needs 60 Iron Ore/min = 1 Miner Mk.1 (60/min on normal).
    by_item = {s.item: s for s in plan.stages}
    assert by_item["Iron Plate"].machine_type == "Constructor"
    assert by_item["Iron Plate"].machine_count == 2
    assert by_item["Iron Ingot"].machine_type == "Smelter"
    assert by_item["Iron Ingot"].machine_count == 2
    assert by_item["Iron Ore"].machine_type == "Miner Mk.1"
    assert by_item["Iron Ore"].machine_count == 1
    assert plan.raw_inputs["Iron Ore"] == pytest.approx(60.0)
    assert plan.total_power_mw == pytest.approx(5.0 + 2 * 4.0 + 2 * 4.0)
    assert plan.generators_needed == {"Biomass Burner": 1}


def test_plan_iron_rods_and_screws_and_belt_splitting() -> None:
    # 120 Screws/min = 3 Constructors (40/min each), needs 30 Iron Rod/min = 2 Constructors,
    # needs 30 Iron Ingot/min = 1 Smelter.
    # On Mk.1 belt (60/min), 120 Screws/min must split across 2 parallel belt lines!
    plan = plan_factory("Screws", 120.0, max_belt_tier=1)
    by_item = {s.item: s for s in plan.stages}
    assert by_item["Screw"].machine_count == 3
    assert by_item["Iron Rod"].machine_count == 2
    assert by_item["Iron Ingot"].machine_count == 1
    assert plan.belt_tier == 1
    assert plan.belt_lines_needed["Screw"] == 2
    assert any("parallel belt lines" in n for n in plan.notes)


def test_plan_reinforced_iron_plates_aggregates_shared_ingots() -> None:
    # 5 RIP/min = 1 Assembler -> needs 30 Iron Plate/min (1.5 -> 2 Constructors, 45 Ingot/min)
    # and 60 Screw/min (1.5 -> 2 Constructors, 15 Rod/min = 1 Constructor, 15 Ingot/min).
    # Total Iron Ingot = 45 + 15 = 60/min = 2 Smelters!
    plan = plan_factory("Reinforced Iron Plate", 5.0, max_belt_tier=2)
    by_item = {s.item: s for s in plan.stages}
    assert by_item["Reinforced Iron Plate"].machine_count == 1
    assert by_item["Iron Plate"].machine_count == 2
    assert by_item["Screw"].machine_count == 2
    assert by_item["Iron Rod"].machine_count == 1
    assert by_item["Iron Ingot"].machine_count == 2
    assert plan.raw_inputs["Iron Ore"] == pytest.approx(60.0)


def test_plan_rotor_and_modular_frame_multistage() -> None:
    rotor = plan_factory("Rotor", 4.0, max_belt_tier=2)
    by_r = {s.item: s for s in rotor.stages}
    assert by_r["Rotor"].machine_count == 1
    assert by_r["Screw"].machine_count == 3  # 100/min -> ceil(100/40) = 3
    # 20 Rod (direct) + 25 Rod (for 100 Screw) = 45 Rod/min -> 3 Constructors
    assert by_r["Iron Rod"].machine_count == 3
    assert rotor.raw_inputs["Iron Ore"] == pytest.approx(45.0)

    mf = plan_factory("Modular Frame", 2.0, max_belt_tier=2)
    by_m = {s.item: s for s in mf.stages}
    assert by_m["Modular Frame"].machine_count == 1
    assert by_m["Reinforced Iron Plate"].machine_count == 1
    # 3 RIP/min needs 36 Ingot/min + 12 Rod/min needs 12 Ingot/min = 48 Iron Ore/min
    assert mf.raw_inputs["Iron Ore"] == pytest.approx(48.0)


def test_plan_coal_power() -> None:
    plan = plan_factory("Coal Power", 300.0, max_belt_tier=2, miner_tier=1, node_purity="normal")
    assert plan.target_item == "Coal Power"
    assert plan.generators_needed == {"Coal Generator": 4}
    assert plan.power_generated_mw == pytest.approx(300.0)
    assert plan.raw_inputs["Coal"] == pytest.approx(60.0)
    assert plan.raw_inputs["Water"] == pytest.approx(180.0)
    by_item = {s.item: s for s in plan.stages}
    assert by_item["Coal"].machine_count == 1
    assert by_item["Water"].machine_count == 2


def test_recipe_catalog_from_api() -> None:
    api_payload = {
        "production_recipes": [
            {
                "class": "Recipe_IronPlate",
                "name": "Iron Plate",
                "duration": 6.0,
                "inputs": [{"item": "Iron Ingot", "amount": 3}],
                "outputs": [{"item": "Iron Plate", "amount": 2}],
                "produced_in": ["Build_ConstructorMk1"],
            }
        ]
    }
    cat = RecipeCatalog.from_api(api_payload)
    rec = cat.get_recipe("Iron Plate")
    assert rec is not None
    assert rec.machine == "Constructor"
    assert rec.outputs_per_min["Iron Plate"] == pytest.approx(20.0)


# ---------------------------------------------------------------------------
# 2. Layout Engine Geometry & Validation Tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "target,rate,pole_tier",
    [
        ("Iron Plate", 40.0, 1),
        ("Screw", 80.0, 1),
        ("Reinforced Iron Plate", 5.0, 1),
        ("Rotor", 4.0, 2),
        ("Modular Frame", 2.0, 1),
        ("Coal Power", 150.0, 1),
    ],
)
def test_layout_engine_geometry_valid(target: str, rate: float, pole_tier: int) -> None:
    plan = plan_factory(target, rate, max_belt_tier=2)
    bp = design_facility(plan, anchor=(1000.0, 2000.0, 0.0), pole_tier=pole_tier)
    errors = validate_blueprint(bp)
    assert errors == [], f"Blueprint errors for {target}: {errors}"
    # Origin must be aligned to 800cm foundation grid
    assert bp.origin_x % GRID_SIZE_CM == 0
    assert bp.origin_y % GRID_SIZE_CM == 0
    # Must have foundations, poles, wires, and conveyors
    assert any(b.role == "foundation" for b in bp.buildings)
    assert any(b.role == "power_pole" for b in bp.buildings)
    assert len(bp.wires) > 0
    assert len(bp.conveyors) > 0


def test_layout_avoids_existing_buildables() -> None:
    plan = plan_factory("Iron Plate", 20.0)
    existing = [
        {
            "id": "Existing_HUB",
            "position": {"x": 1600.0, "y": 1600.0, "z": 0.0},
            "bounds_extent": {"x": 1200.0, "y": 1200.0, "z": 800.0},
        }
    ]
    bp = design_facility(plan, anchor=(800.0, 800.0, 0.0), existing_buildables=existing)
    assert validate_blueprint(bp) == []
    # Platform should have shifted clear of (1600, 1600)
    min_x, max_x = bp.origin_x, bp.origin_x + bp.grid_cols * GRID_SIZE_CM
    min_y, max_y = bp.origin_y, bp.origin_y + bp.grid_rows * GRID_SIZE_CM
    overlaps = (1600 + 1200 > min_x) and (1600 - 1200 < max_x) and (1600 + 1200 > min_y) and (1600 - 1200 < max_y)
    assert not overlaps


def test_layout_manifold_splitters_and_mergers() -> None:
    # 40 Iron Plate/min: 1 Miner -> 2 Smelters (needs Splitters) -> 2 Constructors (needs Mergers + Splitters) -> 1 Storage (needs Mergers)
    plan = plan_factory("Iron Plate", 40.0)
    bp = design_facility(plan)
    assert validate_blueprint(bp) == []
    splitters = [b for b in bp.buildings if b.role == "splitter"]
    mergers = [b for b in bp.buildings if b.role == "merger"]
    assert len(splitters) >= 2
    assert len(mergers) >= 2


def test_layout_distant_miner_inserts_relay_poles_under_100m() -> None:
    plan = plan_factory("Iron Plate", 20.0)
    # Place a node 25,000 cm (250m) away; platform anchors near node, so add a second resource or distant anchor
    # Test directly with 2 raw resources far apart: Steel Beam (Iron Ore + Coal 250m apart)
    steel_plan = plan_factory("Steel Beam", 15.0)
    world_nodes = [
        {"id": "Node_Iron_A", "resource": "Iron Ore", "purity": "normal", "occupied": False,
         "position": {"x": 0.0, "y": 0.0, "z": 0.0}, "distance": 100.0},
        {"id": "Node_Coal_Far", "resource": "Coal", "purity": "normal", "occupied": False,
         "position": {"x": 0.0, "y": 25000.0, "z": 0.0}, "distance": 25000.0},
    ]
    bp = design_facility(steel_plan, world_nodes=world_nodes, pole_tier=1)
    assert validate_blueprint(bp) == []
    assert all(w.distance_cm <= MAX_WIRE_LENGTH_CM for w in bp.wires)


# ---------------------------------------------------------------------------
# 3. Build Executor & Mock Server End-to-End Tests
# ---------------------------------------------------------------------------

def test_executor_material_check_blocks_when_missing() -> None:
    server = MockServer(port=0).start()
    try:
        plan = plan_factory("Iron Plate", 20.0)
        bp = design_facility(plan)
        with PioneerClient(server.url) as client:
            executor = FactoryBuildExecutor(client, check_materials_before_build=True)
            res = executor.execute(bp)
            assert res.status == "missing_materials"
            assert len(res.missing_materials) > 0
            assert len(res.placed_ids) == 0
    finally:
        server.stop()


def test_executor_end_to_end_step_order_and_verification() -> None:
    server = MockServer(port=0).start()
    try:
        server.world.no_cost_mode = True
        with PioneerClient(server.url) as client:
            nodes = client.get_world_nodes(unoccupied_only=True)["data"]["nodes"]
            plan = plan_factory("Iron Plate", 40.0, max_belt_tier=1)
            bp = design_facility(plan, world_nodes=nodes)
            executor = FactoryBuildExecutor(client, check_materials_before_build=True)
            res = executor.execute(bp)

            assert res.status == "completed", f"Errors: {res.errors}"
            assert len(res.placed_ids) == len(bp.buildings)
            assert res.verification["verified"] is True
            assert res.verification["machines_powered"] == res.verification["machines_expected"]
            assert res.verification["machines_with_recipe"] == res.verification["machines_expected"]

            # Verify strict dependency phase ordering:
            # All foundations before miners, miners before machines, machines before conveyors, conveyors before wires.
            phases = [s.phase for s in res.steps]
            last_found = max(i for i, p in enumerate(phases) if p == "foundation")
            first_miner = min(i for i, p in enumerate(phases) if p == "miner")
            first_machine = min(i for i, p in enumerate(phases) if p == "machine")
            first_conv = min(i for i, p in enumerate(phases) if p == "conveyor")
            first_wire = min(i for i, p in enumerate(phases) if p == "wire")
            assert last_found < first_miner < first_machine < first_conv < first_wire
    finally:
        server.stop()


def test_executor_respects_pause_mid_build() -> None:
    server = MockServer(port=0).start()
    try:
        server.world.no_cost_mode = True
        plan = plan_factory("Iron Plate", 20.0)
        bp = design_facility(plan)
        with PioneerClient(server.url) as client:
            orig_place = client.build_place
            calls = 0

            def pause_after_three(*args: Any, **kwargs: Any) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if calls == 3:
                    server.world.paused = True
                    server.world.pause_reason = "player manual takeover"
                return orig_place(*args, **kwargs)

            client.build_place = pause_after_three  # type: ignore[method-assign]
            executor = FactoryBuildExecutor(client, check_materials_before_build=False)
            res = executor.execute(bp)
            assert res.status == "paused"
            assert len(res.placed_ids) == 2
    finally:
        server.stop()


def test_cli_plan_and_build_factory(capsys: pytest.CaptureFixture[str]) -> None:
    # Offline plan-factory
    rc = cli.run(["--compact", "plan-factory", "Reinforced", "Iron", "Plate", "--rate", "5", "--offline"])
    assert rc == cli.EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["blueprint"]["plan"]["target_item"] == "Reinforced Iron Plate"

    # Live build-factory against MockServer
    server = MockServer(port=0).start()
    try:
        server.world.no_cost_mode = True
        rc2 = cli.run(["--url", server.url, "--compact", "build-factory", "Iron", "Plate", "--rate", "20"])
        assert rc2 == cli.EXIT_OK
        out2 = json.loads(capsys.readouterr().out)
        assert out2["ok"] is True
        assert out2["result"]["status"] == "completed"
        assert out2["result"]["verification"]["verified"] is True
    finally:
        server.stop()


def test_planner_deduplicates_consecutive_chat() -> None:
    from agent.planner import Planner

    server = MockServer(port=0).start()
    try:
        with PioneerClient(server.url) as client:
            p = Planner(client=client)
            p.say("I don't know how to get Modular Frame yet.")
            p.say("I don't know how to get Modular Frame yet.")
            p.say("I don't know how to get Modular Frame yet.")
            p.say("Moving to Iron Ore node.")
            p.say("I don't know how to get Modular Frame yet.")
            assert len(p.log) == 3
            assert len(server.world.chat) == 3
    finally:
        server.stop()
