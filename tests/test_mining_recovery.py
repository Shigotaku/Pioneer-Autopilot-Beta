"""Depleted surface-deposit skipping, pause/unpause chisel-hold restart, and game-time stall check."""

from __future__ import annotations

from agent.mining_recovery import DepletedTracker, GameTimeStall, is_surface_deposit
from agent.ore_access import OreAccessScanner
from agent.planner import Planner, Task


def node(nid, res, dist, **kw):
    return {"id": nid, "resource": res, "distance": dist, "position": {"x": -61800.0, "y": 194600.0, "z": -1950.0},
            "purity": "normal", "occupied": False, **kw}


def live_nodes():
    return [node("BP_ResourceDeposit881_4", "Iron Ore", 283.0),
            node("BP_ResourceNode580", "Iron Ore", 303.0)]


def state(t, iron, mining=False, node_id="", nodes=None):
    return {
        "ok": True,
        "game_time_seconds": t,
        "autopilot_paused": False,
        "is_mining": mining,
        "mining_node_id": node_id,
        "movement": {"status": "cancelled", "has_target": False},
        "pioneer": {"position": {"x": -61814.0, "y": 194374.0, "z": -1895.0}, "health": 100,
                    "inventory": [{"item": "Iron Ore", "amount": iron}]},
        "resource_nodes": live_nodes() if nodes is None else nodes,
        "commands": [],
    }


class FakeClient:
    def __init__(self, states):
        self.states = list(states)
        self.calls = []

    def get_state(self, peek=False):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def mine(self, resource=None, node_id=None, amount=1, duration=None):
        self.calls.append(("mine", node_id))
        return {"ok": True, "data": {"needs_move": False}}

    def _request(self, method, path, json=None, params=None):
        self.calls.append((path, json))
        return {"ok": True}

    def __getattr__(self, name):
        def any_call(*a, **kw):
            self.calls.append((name, kw))
            return {"ok": True}
        return any_call


# ------------------------------------------------------------ depleted deposits
def test_deposit_zero_gain_stop_is_skipped_and_permanent_node_selected():
    tr = DepletedTracker()
    sc = OreAccessScanner()
    assert sc.select(state(1, 21), "Iron Ore").node["id"] == "BP_ResourceDeposit881_4"
    assert tr.note_session_end("BP_ResourceDeposit881_4", 0, 10.0) == "depleted"
    tr.sync_scanner(sc, 10.0)
    choice = sc.select(state(11, 21), "Iron Ore")
    assert choice.node["id"] == "BP_ResourceNode580"
    assert any(r["node_id"] == "BP_ResourceDeposit881_4" for r in choice.rejected)


def test_deposit_that_yielded_ore_is_mined_out_but_permanent_node_is_not():
    tr = DepletedTracker()
    assert is_surface_deposit("BP_ResourceDeposit881_4")
    assert not is_surface_deposit("BP_ResourceNode580")
    assert tr.note_session_end("BP_ResourceDeposit881_4", 21, 5.0) == "depleted"
    assert tr.note_session_end("BP_ResourceNode580", 10, 6.0) is None
    assert tr.is_skipped("BP_ResourceDeposit881_4", 1000.0)
    assert not tr.is_skipped("BP_ResourceNode580", 1000.0)


def test_permanent_node_zero_gain_gets_cooldown_only_after_repeats():
    tr = DepletedTracker()
    assert tr.note_session_end("BP_ResourceNode580", 0, 0.0) is None
    assert not tr.is_skipped("BP_ResourceNode580", 1.0)
    assert tr.note_session_end("BP_ResourceNode580", 0, 2.0) == "cooldown"
    assert tr.is_skipped("BP_ResourceNode580", 3.0)
    assert not tr.is_skipped("BP_ResourceNode580", 100.0)


def test_session_end_after_pause_is_not_treated_as_depletion():
    tr = DepletedTracker()
    assert tr.note_session_end("BP_ResourceDeposit881_4", 0, 5.0, after_pause=True) is None
    assert not tr.is_skipped("BP_ResourceDeposit881_4", 6.0)


def test_planner_moves_off_depleted_deposit_to_permanent_node():
    # Deposit session requested, next tick not mining and no ore gained -> deposit skipped.
    states = [state(100.0, 21), state(101.5, 21)]
    client = FakeClient(states)
    p = Planner(client=client)
    p.scanner_ping.ping = lambda reason="": {"sent": False}
    task = Task(kind="acquire", item="Iron Ore", amount=200)
    p._session_node, p._session_item, p._session_have = "BP_ResourceDeposit881_4", "Iron Ore", 21
    p._session_open = True
    p._mining_target_id = "BP_ResourceDeposit881_4"
    p.step()  # t=100 first observation
    p.step()  # t=101.5 session ended with 0 gain
    assert "BP_ResourceDeposit881_4" in p.depleted.depleted
    assert p._mining_target_id != "BP_ResourceDeposit881_4"
    p._mine_raw_resource(task, state(103.0, 21), 179)
    assert p._mining_target_id == "BP_ResourceNode580"


# ------------------------------------------------------------ game-time stall
def test_game_time_stall_detected_and_resume_reported():
    g = GameTimeStall()
    assert g.observe(10.0) == "ok"
    assert g.observe(11.5) == "ok"
    assert g.observe(11.5) == "ok"       # first unchanged tick: not yet a stall
    assert g.observe(11.5) == "stalled"  # second consecutive unchanged tick
    assert g.observe(11.5) == "stalled"
    assert g.observe(13.0) == "resumed"
    assert g.observe(14.5) == "ok"


def test_pause_while_mining_then_unpause_restarts_e_hold_from_scratch():
    seq = [
        state(200.0, 22, mining=True, node_id="BP_ResourceNode580"),
        state(201.5, 23, mining=True, node_id="BP_ResourceNode580"),
        state(201.5, 23, mining=True, node_id="BP_ResourceNode580"),  # paused
        state(201.5, 23, mining=False, node_id=""),                  # paused, hold dropped
        state(201.5, 23, mining=False, node_id=""),
        state(203.0, 23, mining=False, node_id=""),                  # unpaused
    ]
    client = FakeClient(seq)
    p = Planner(client=client)
    p.tasks.append(Task(kind="acquire", item="Iron Ore", amount=200))
    p._mining_target_id = "BP_ResourceNode580"
    for _ in seq:
        p.step()
    assert ("/api/input/key", {"key": "E", "action": "release"}) in client.calls
    assert ("mine", "BP_ResourceNode580") in client.calls
    # the pause must not have marked the permanent node as depleted / cooling down
    assert "BP_ResourceNode580" not in p.depleted.depleted
    assert "BP_ResourceNode580" not in p.depleted.cooldown_until
    assert not p.game_stall.stalled


def test_stall_without_mining_does_not_restart_chisel():
    seq = [state(50.0, 22), state(50.0, 22), state(50.0, 22), state(51.5, 22)]
    client = FakeClient(seq)
    p = Planner(client=client)
    p.plan_autonomous = lambda st: None  # stay idle: no mining task at all
    for _ in seq:
        p.step()
    assert not any(c[0] == "/api/input/key" for c in client.calls)
    assert not any(c[0] == "mine" for c in client.calls)
