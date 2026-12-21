"""Tests for SharedMemory, ScoutAgent, DefenderAgent, and unified tech-tree coordination."""

from __future__ import annotations

import pytest

from agent.client import PioneerClient
from agent.defender import DefenderAgent
from agent.mock_server import MockServer
from agent.planner import Planner
from agent.scout import ScoutAgent
from agent.shared_memory import SharedMemory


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


def test_shared_memory_tracks_sectors_nodes_threats_and_tech_tree(server, client):
    mem = SharedMemory()
    state = client.get_state(peek=True)
    mem.update_from_state(state, now=100.0)

    assert mem.sector_for({"x": 0.0, "y": 0.0, "z": 0.0}) in mem.explored_sectors
    assert len(mem.discovered_nodes) == 3
    assert mem.tech_tree.has_hub is True
    assert mem.tech_tree.next_recommended_goal() == "Base Building"
    assert len(mem.tech_tree.unlocked_recipes) > 0

    mem.record_threat("hog_1", "Fluffy-tailed Hog", {"x": 1000.0, "y": 0.0, "z": 0.0}, radius=800.0, now=100.0)
    assert "hog_1" in mem.threat_zones
    assert mem.prune_stale_threats(max_age_seconds=50.0, now=200.0) == 1
    assert "hog_1" not in mem.threat_zones


def test_scout_maps_sectors_and_avoids_threats(server, client):
    mem = SharedMemory()
    scout = ScoutAgent(client=client, memory=mem)
    state = client.get_state(peek=True)
    stats = scout.observe(state, scan_world_nodes=True, now=10.0)

    assert stats["total_sectors"] >= 1
    assert stats["total_nodes"] == 3

    # Mark east sector as dangerous; Scout must pick a safe unexplored waypoint
    mem.record_threat("spitter_1", "Plasma Spitter", {"x": 3000.0, "y": 1000.0, "z": 0.0}, radius=1500.0, now=10.0)
    wp = scout.next_exploration_waypoint()
    assert wp is not None
    assert scout.is_point_safe(wp) is True

    # Locating Iron Ore returns the known safe node from SharedMemory
    iron_pos = scout.locate_resource_for_tech_tree("Iron Ore")
    assert iron_pos == {"x": 1500.0, "y": 0.0, "z": 0.0}


def test_defender_engages_xeno_zapper_and_retreats_on_low_hp(server, client):
    mem = SharedMemory()
    defender = DefenderAgent(client=client, memory=mem)

    # Hostile close to pioneer with full HP -> engage with Xeno-Zapper
    state = client.get_state(peek=True)
    state["hostiles"] = [{"id": "hog_close", "type": "Fluffy-tailed Hog", "position": {"x": 200.0, "y": 0.0, "z": 0.0}}]
    act = defender.evaluate(state)
    assert act.action == "engage_xeno_zapper"
    assert act.threat_id == "hog_close"
    assert server.world.look_target == {"x": 200.0, "y": 0.0, "z": 0.0}

    # Same hostile when pioneer HP is critically low -> retreat away from threat
    state["pioneer"]["health"] = 20.0
    state["pioneer"]["max_health"] = 100.0
    retreat = defender.evaluate(state)
    assert retreat.action == "retreat"
    assert retreat.waypoint is not None
    assert retreat.waypoint["x"] < 0.0  # moving away from threat at x=+200


def test_defender_routes_around_danger_zone(server, client):
    mem = SharedMemory()
    defender = DefenderAgent(client=client, memory=mem)
    mem.record_threat("stinger_1", "Stinger", {"x": 1000.0, "y": 0.0, "z": 0.0}, radius=600.0)

    start = {"x": 0.0, "y": 0.0, "z": 0.0}
    goal = {"x": 2000.0, "y": 0.0, "z": 0.0}
    safe_wp = defender.compute_safe_waypoint(start, goal)
    # Straight line crosses threat at (1000, 0), so detour must offset perpendicular in Y
    assert abs(safe_wp["y"]) >= 900.0


def test_planner_scout_defender_share_memory_and_tech_tree(server, client):
    planner = Planner(client=client)
    assert planner.scout is not None
    assert planner.defender is not None
    assert planner.scout.memory is planner.memory
    assert planner.defender.memory is planner.memory

    server.world.queue_chat_command("/ai scout")
    planner.step()
    assert planner.memory.tech_tree.next_recommended_goal() == "Base Building"
    assert len(planner.memory.discovered_nodes) == 3
    assert len(planner.memory.explored_sectors) >= 1


def test_chat_port_three_way_consensus_gate():
    from agent.chat_port import ChatPort

    port = ChatPort()
    prop = port.propose("builder", "possible: Iron Plate factory ready", kind="possible")
    # Proposer (builder) alone cannot post to the channel
    assert len(port.recent()) == 0

    # Second vote (scout) still waits for all 3 lower agents
    assert port.approve(prop.proposal_id, "scout") is None
    assert len(port.recent()) == 0

    # Third vote (defender) completes 3-way consensus -> emits exactly ONE message
    msg = port.approve(prop.proposal_id, "defender")
    assert msg is not None
    assert msg.text == "possible: Iron Plate factory ready"
    assert set(msg.approvers) == {"builder", "scout", "defender"}
    assert len(port.recent()) == 1

    # Rejection prevents a unilateral message from ever being posted
    prop2 = port.propose("scout", "not possible: northern cliff blocked", kind="not_possible")
    assert port.reject(prop2.proposal_id, "defender", reason="alternate path open") is True
    assert port.approve(prop2.proposal_id, "builder") is None
    assert len(port.recent()) == 1


def test_health_agent_top_orchestrator_curates_details_and_overrides(server, client):
    from agent.chat_port import ChatPort
    from agent.health import HealthAgent

    mem = SharedMemory()
    port = ChatPort()
    health = HealthAgent(client=client, memory=mem, chat_port=port)

    # Healthy pioneer -> green-light directive with curated details & low-berry note
    state = client.get_state(peek=True)
    mem.update_from_state(state)
    d_ok = health.issue_directive(state)
    assert d_ok.mode == "proceed"
    assert d_ok.curated_details["low_berries"] is True
    assert d_ok.curated_details["next_tech_goal"] == "Base Building"
    # Low-berries note is only a proposal until builder, scout, and defender all approve
    assert port.recent() == []
    assert any("Paleberries" in p.text for p in port.pending_proposals())

    # Low HP with Paleberry in inventory -> heal directive overrides lower agents
    server.world.add("Paleberry", 3)
    state_low = client.get_state(peek=True)
    state_low["pioneer"]["health"] = 50.0
    state_low["pioneer"]["max_health"] = 100.0
    d_heal = health.issue_directive(state_low)
    assert d_heal.mode == "heal"
    assert d_heal.item_used == "Paleberry"

    # Critical HP with NO consumables -> retreat directive posted to ChatPort
    server.world.inventory.clear()
    state_crit = client.get_state(peek=True)
    state_crit["pioneer"]["health"] = 20.0
    state_crit["pioneer"]["max_health"] = 100.0
    d_retreat = health.issue_directive(state_crit)
    assert d_retreat.mode == "retreat"
    # Retreat note is gated too: not on the channel until consensus
    assert port.has_retreat_request() is False
    retreat_props = [p for p in port.pending_proposals() if p.kind == "retreat"]
    assert len(retreat_props) == 1


def test_session_complete_returns_to_main_menu_without_closing_game(server, client):
    returned_to_menu: list[bool] = []
    planner = Planner(
        client=client,
        return_to_menu_on_done=True,
        on_session_complete=lambda: returned_to_menu.append(True),
    )
    server.world.queue_chat_command("/ai status")
    planner.step()  # runs status task
    planner.step()  # finishes command and triggers return-to-main-menu hook
    assert returned_to_menu == [True]
    assert planner.session_completed is True
    assert server.world.paused is True


def _approve_all(port, proposal_id):
    results = [port.approve(proposal_id, v) for v in ("builder", "scout", "defender")]
    return results


def test_health_low_berries_note_requires_consensus_before_emission(server, client):
    from agent.chat_port import ChatPort
    from agent.health import HealthAgent

    mem = SharedMemory()
    port = ChatPort()
    health = HealthAgent(client=client, memory=mem, chat_port=port)
    state = client.get_state(peek=True)
    mem.update_from_state(state)

    for _ in range(3):  # repeated ticks must not duplicate or leak the note
        health.issue_directive(state)
    assert port.recent() == []
    pending = [p for p in port.pending_proposals() if "Paleberries" in p.text]
    assert len(pending) == 1
    assert pending[0].proposer == "health"
    pid = pending[0].proposal_id

    # Health cannot approve its own note, and cannot sneak it out via post()
    assert port.approve(pid, "health") is None
    port.post("health", "low berries, grab Paleberries along path", kind="info",
              approvers=("builder", "scout", "defender"))
    assert port.recent() == []

    # Two of three votes: still nothing emitted
    assert port.approve(pid, "builder") is None
    assert port.approve(pid, "scout") is None
    assert port.recent() == []

    # Third vote: exactly one agreed message is emitted
    msg = port.approve(pid, "defender")
    assert msg is not None
    assert msg.sender == "health"
    assert msg.text == "low berries, grab Paleberries along path"
    assert set(msg.approvers) == {"builder", "scout", "defender"}
    assert len(port.recent()) == 1

    # Re-approving an already posted proposal emits nothing new
    assert port.approve(pid, "defender") is None
    assert len(port.recent()) == 1


def test_direct_post_never_bypasses_consensus_for_any_agent():
    from agent.chat_port import ChatPort

    port = ChatPort()
    for sender in ("health", "builder", "scout", "defender"):
        prop = port.post(sender, f"{sender} says hello", approvers=("builder", "scout", "defender"))
        assert prop.posted_message_id is None
    assert port.recent() == []
    assert len(port.pending_proposals()) == 4

    # Internal emitter refuses calls without the gate token or without full consensus
    import pytest as _pytest
    with _pytest.raises(PermissionError):
        port._emit(object(), "health", "forged", "info", ("builder", "scout", "defender"), 0, None)
    with _pytest.raises(PermissionError):
        port._emit(port._emit_token, "health", "forged", "info", ("builder",), 0, None)
    assert port.recent() == []

    # A rejected proposal never appears even if others approve afterwards
    rej = port.propose("health", "not possible: blocked")
    port.approve(rej.proposal_id, "builder")
    assert port.reject(rej.proposal_id, "scout", reason="path open") is True
    assert port.approve(rej.proposal_id, "defender") is None
    assert port.recent() == []


def test_health_retreat_note_emitted_once_after_consensus(server, client):
    from agent.chat_port import ChatPort
    from agent.health import HealthAgent

    mem = SharedMemory()
    port = ChatPort()
    health = HealthAgent(client=client, memory=mem, chat_port=port)
    state = client.get_state(peek=True)
    state["pioneer"]["health"] = 20.0
    state["pioneer"]["max_health"] = 100.0
    d = health.issue_directive(state)
    assert d.mode == "retreat"
    assert port.recent() == []
    retreat = [p for p in port.pending_proposals() if p.kind == "retreat"]
    assert len(retreat) == 1
    results = _approve_all(port, retreat[0].proposal_id)
    assert results[0] is None and results[1] is None and results[2] is not None
    assert port.has_retreat_request() is True
    assert len([m for m in port.recent() if m.kind == "retreat"]) == 1
