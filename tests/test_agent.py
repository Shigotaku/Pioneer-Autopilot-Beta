"""End-to-end tests for the Pioneer Autopilot agent against the mock mod server."""

from __future__ import annotations

import pytest

from agent.client import PioneerClient
from agent.llm import build_llm
from agent.mock_server import MockServer
from agent.planner import Planner, normalize_item


@pytest.fixture()
def server():
    srv = MockServer(port=0).start()
    yield srv
    srv.stop()


@pytest.fixture()
def client(server):
    with PioneerClient(server.url) as c:
        yield c


def run_until(planner: Planner, predicate, max_steps: int = 400) -> bool:
    for _ in range(max_steps):
        planner.step()
        if predicate():
            return True
    return False


def test_health_and_state(client):
    assert client.health()["ok"] is True
    state = client.get_state()
    assert state["pioneer"]["present"] is True
    assert {n["resource"] for n in state["resource_nodes"]} == {"Iron Ore", "Copper Ore", "Limestone"}
    assert state["hub"]["available_milestones"][0]["name"] == "Base Building"


def test_normalize_item():
    assert normalize_item("iron") == "Iron Ore"
    assert normalize_item("iron plates") == "Iron Plate"
    assert normalize_item("screws") == "Screw"


def test_llm_selection_without_keys(monkeypatch):
    for key in ("XAI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OLLAMA_HOST", "PIONEER_LLM_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    assert build_llm() is None
    monkeypatch.setenv("XAI_API_KEY", "test-key-not-real")
    llm = build_llm()
    assert llm is not None and llm.provider == "xai"


def test_command_mine_iron(server, client):
    planner = Planner(client=client)
    server.world.queue_chat_command("/ai mine 5 iron")
    ok = run_until(planner, lambda: server.world.inventory.get("Iron Ore", 0) >= 5)
    assert ok, server.world.inventory
    # Hand-mining now follows the shared 100-200 stack rule, so "mine 5 iron" keeps mining to the
    # stack target before reporting done.
    ok = run_until(planner, lambda: any("Done" in m or "Finished" in m for m in server.world.chat))
    assert ok, server.world.chat
    assert server.world.inventory.get("Iron Ore", 0) >= 100
    assert any("Done" in m or "Finished" in m for m in server.world.chat)


def test_command_craft_plates(server, client):
    planner = Planner(client=client)
    server.world.queue_chat_command("/ai craft 4 iron plates")
    ok = run_until(planner, lambda: server.world.inventory.get("Iron Plate", 0) >= 4)
    assert ok, server.world.inventory


def test_pause_blocks_actions_and_autonomy(server, client):
    planner = Planner(client=client)
    server.world.queue_chat_command("/ai pause")
    for _ in range(5):
        planner.step()
    assert server.world.paused is True
    assert server.world.inventory == {}
    assert client.mine(resource="Iron Ore")["status_code"] == 409
    server.world.queue_chat_command("/ai resume")
    assert server.world.paused is False


def test_stop_clears_tasks(server, client):
    planner = Planner(client=client)
    server.world.queue_chat_command("/ai mine 50 copper")
    planner.step()
    server.world.queue_chat_command("/ai stop")
    planner.step()
    assert server.world.paused is True
    assert len(planner.tasks) == 0


def test_autonomous_completes_first_milestone(server, client):
    planner = Planner(client=client)
    ok = run_until(planner, lambda: "Base Building" in server.world.completed, max_steps=800)
    assert ok, (server.world.inventory, server.world.active, server.world.paid, planner.log)
    assert server.world.active in (None, "Logistics")


def test_command_priority_over_autonomy(server, client):
    planner = Planner(client=client)
    planner.step()  # autonomous selects milestone
    server.world.queue_chat_command("/ai mine 3 limestone")
    ok = run_until(planner, lambda: server.world.inventory.get("Limestone", 0) >= 3)
    assert ok, server.world.inventory


def test_cli_command_relay(server, client):
    client.send_command("/ai status")
    state = client.get_state()
    assert state["commands"][0]["text"] == "status"
    planner = Planner(client=client)
    client.send_command("status")
    planner.step()
    planner.step()
    assert any("Status:" in m for m in server.world.chat)


def test_build_and_dismantle(server, client):
    server.world.inventory.update({"Iron Plate": 2, "Iron Rod": 4})
    res = client.build("Constructor")
    assert res["ok"], res
    bid = res["data"]["id"]
    res = client.dismantle(building_id=bid)
    assert res["ok"], res
