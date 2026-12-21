"""Tests for the physical human-like action engine, opportunistic pickup, and Build Gun recycling."""

from __future__ import annotations

import pytest

from agent.client import PioneerClient
from agent.mock_server import MockServer
from agent.planner import Planner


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


def test_physical_proximity_checks(server, client):
    # Pioneer starts at (0, 0, 0); Iron node is at (1500, 0, 0) -> out of 350cm mining reach
    mine_resp = client.mine(node_id="Node_Iron_1", amount=1)
    assert mine_resp["ok"] is True
    assert mine_resp["data"]["needs_move"] is True

    # Build target at (5000, 0, 0) -> out of 2500cm Build Gun reach
    build_resp = client.build_place("Recipe_ConstructorMk1_C", 5000.0, 0.0, 0.0)
    assert build_resp["ok"] is True
    assert build_resp["data"]["needs_move"] is True

    # Move pioneer far from HUB (-200, -200) -> HUB (> 500cm) and Craft Bench (> 400cm) require walking
    server.world.pos = {"x": 1000.0, "y": 0.0, "z": 0.0}
    hub_resp = client.hub("select", "Base Building")
    assert hub_resp["ok"] is True
    assert hub_resp["data"]["needs_move"] is True

    craft_resp = client.craft("Recipe_IngotIron", 1)
    assert craft_resp["ok"] is True
    assert craft_resp["data"]["needs_move"] is True


def test_physical_look_and_build_gun_hologram_preview(server, client):
    look_resp = client.look(500.0, 0.0, 0.0, duration=1.0)
    assert look_resp["ok"] is True
    assert server.world.look_target == {"x": 500.0, "y": 0.0, "z": 0.0}

    server.world.add("Iron Plate", 5)
    server.world.add("Iron Rod", 5)
    prev = client.build("Recipe_ConstructorMk1_C", position={"x": 300.0, "y": 0.0, "z": 0.0}, preview_only=True)
    assert prev["ok"] is True
    assert prev["data"]["preview"] is True
    assert prev["data"]["build_gun_equipped"] is True
    state = client.get_state(peek=True)
    assert state["build_gun_equipped"] is True


def test_opportunistic_pickup_config_and_immediate_path(server, client):
    state = client.get_state(peek=True)
    assert state["opportunistic_pickup"] is True
    assert state["last_pickup"] is None

    # Toggle opportunistic pickup off and back on via /api/autopilot
    off = client.autopilot("status", opportunistic_pickup=False)
    assert off["ok"] is True
    assert off["data"]["opportunistic_pickup"] is False

    on = client.autopilot("status", opportunistic_pickup=True)
    assert on["ok"] is True
    assert on["data"]["opportunistic_pickup"] is True

    # Place a Paleberry bush directly along the pioneer's walking path to (1500, 0, 0)
    server.world.world_pickups.append({
        "id": "Berry_1",
        "item": "Paleberry",
        "kind": "berry",
        "amount": 2,
        "position": {"x": 750.0, "y": 50.0, "z": 0.0},
    })
    client.move(1500.0, 0.0, 0.0)
    st = client.get_state(peek=True)
    assert st["last_pickup"] is not None
    assert st["last_pickup"]["item"] == "Paleberry"
    assert st["last_pickup"]["kind"] == "berry"
    assert server.world.inventory.get("Paleberry", 0) == 2


def test_temporary_craft_bench_placement_and_build_gun_recycling(server, client):
    # Remove HUB so no Craft Bench exists in the world, and give pioneer ore + bench materials
    server.world.buildings.clear()
    server.world.pos = {"x": 1500.0, "y": 0.0, "z": 0.0}
    server.world.add("Iron Ore", 4)
    server.world.add("Iron Plate", 3)
    server.world.add("Iron Rod", 3)

    # Also place a permanent player building that must NEVER be dismantled
    server.world.buildings.append({
        "id": "Player_Storage_1",
        "type": "Build_StorageContainerMk1_C",
        "position": {"x": 1600.0, "y": 200.0, "z": 0.0},
    })

    planner = Planner(client=client)
    server.world.queue_chat_command("/ai craft 2 iron ingot")

    placed_temp = False
    for _ in range(30):
        planner.step()
        if planner.temporary_buildings:
            placed_temp = True
        if server.world.inventory.get("Iron Ingot", 0) >= 2 and not planner.temporary_buildings:
            break

    # Sora 2026-12-19: "not a crafter" - no standalone Craft Bench before the HUB is placed.
    assert placed_temp is False, "No standalone Craft Bench may be placed before the HUB"
    assert not any("workbench" in b["type"].lower() for b in server.world.buildings)
    assert len(planner.temporary_buildings) == 0
    # Craft Bench materials stay untouched.
    assert server.world.inventory.get("Iron Plate", 0) == 3
    assert server.world.inventory.get("Iron Rod", 0) == 3
    # Permanent player building must remain untouched!
    assert any(b["id"] == "Player_Storage_1" for b in server.world.buildings)


def test_fresh_save_no_hub_places_hub_when_parts_available(server, client):
    server.world.buildings.clear()
    server.world.onboarding_step = "OB_PlaceHub"
    server.world.add("HUB Parts", 1)
    # Pre-crafting mining targets met (Iron 400, Limestone 800) -> base setup places the HUB.
    server.world.add("Iron Ore", 400)
    server.world.add("Limestone", 800)

    state = client.get_state(peek=True)
    assert state["has_hub"] is False
    assert state["onboarding_step"] == "OB_PlaceHub"
    assert client.hub("pay")["status_code"] == 409

    planner = Planner(client=client)
    for _ in range(120):
        planner.step()
        if any("tradingpost" in b["type"].lower() for b in server.world.buildings):
            break
    assert any("tradingpost" in b["type"].lower() for b in server.world.buildings)


def test_locked_recipe_fallback_and_flexible_suffix(server, client):
    planner = Planner(client=client)
    state = client.get_state(peek=True)
    # Remove Concrete from available_recipes to simulate onboarding lock
    state["available_recipes"] = [r for r in state["available_recipes"] if "Concrete" not in r]
    assert planner._can_acquire("Concrete", state) is False
    assert planner._can_acquire("Iron Plate", state) is True
    # Flexible _C suffix matching
    assert planner._resolve_recipe("Recipe_IngotIron", state) == "Recipe_IngotIron_C"
    assert planner._resolve_recipe("Recipe_IngotIron_C", state) == "Recipe_IngotIron_C"
