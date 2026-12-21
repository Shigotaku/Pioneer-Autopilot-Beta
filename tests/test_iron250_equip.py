"""400 Iron Ore per-node cap (was 250) (hard stop + chunk clamping), no 80-attempt give-up on stack mining,
and the Xeno-Zapper equip -> holster to chisel sequence before the E-key mining hold."""

from __future__ import annotations

from agent.mining_config import IRON_ORE_PER_NODE, cap_target_to_capacity, select_ore_target
from agent.planner import MINE_REQUEST_CHUNK, Planner, Task, inventory_counts


def make_state(iron_stacks, extra=None, **kw):
    inv = [{"item": "Xeno-Zapper", "amount": 1}, {"item": "Limestone", "amount": 60}]
    inv += [{"item": "Iron Ore", "amount": a} for a in iron_stacks]
    s = {
        "ok": True, "game_time_seconds": 10.0, "is_mining": False, "mining_node_id": "",
        "onboarding_step": "OS_EquipXenoZapper",
        "movement": {"status": "cancelled", "has_target": False},
        "pioneer": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "health": 100, "inventory": inv},
        "resource_nodes": [{"id": "BP_ResourceNode580", "resource": "Iron Ore", "distance": 300.0,
                            "position": {"x": 100.0, "y": 0.0, "z": 0.0}, "purity": "impure", "occupied": False}],
        "commands": [],
    }
    s.update(kw)
    return s


class FakeClient:
    def __init__(self):
        self.calls = []

    def get_state(self, peek=False):
        return make_state([100, 86])

    def mine(self, resource=None, node_id=None, amount=1, duration=None):
        self.calls.append(("mine", node_id, amount))
        return {"ok": True, "data": {"needs_move": False}}

    def _request(self, method, path, json=None, params=None):
        self.calls.append((path, json))
        return {"ok": True}

    def __getattr__(self, name):
        def any_call(*a, **kw):
            self.calls.append((name, kw))
            return {"ok": True}
        return any_call


def iron_task(p):
    t = Task(kind="acquire", item="Iron Ore", amount=30, objective_amount=30)
    p.tasks.append(t)
    return t


def keys(client):
    return [c[1]["key"] for c in client.calls if c[0] == "/api/input/key"]


def mines(client):
    return [c for c in client.calls if c[0] == "mine"]


# ---------------------------------------------------------------- 400 cap
def test_iron_cap_is_400_and_copper_stays_200():
    assert IRON_ORE_PER_NODE == 400
    assert select_ore_target("Iron Ore", 150) == 400
    assert select_ore_target("Copper Ore", 150) == 200


def test_inventory_counts_sum_across_iron_stacks():
    assert inventory_counts(make_state([100, 100]))["Iron Ore"] == 200
    assert inventory_counts(make_state([100, 100, 50]))["Iron Ore"] == 250


def test_four_free_slots_allow_400_three_free_slots_cap_at_300():
    junk = [("Item%d" % i, 1) for i in range(20)]  # 24 slots -> 4 free
    s4 = {"max_slots": 24, "pioneer": {"inventory": [{"item": i, "amount": a} for i, a in junk]}}
    assert cap_target_to_capacity(400, 0, s4, "Iron Ore") == 400
    junk3 = [("Item%d" % i, 1) for i in range(21)]  # 3 free
    s3 = {"max_slots": 24, "pioneer": {"inventory": [{"item": i, "amount": a} for i, a in junk3]}}
    assert cap_target_to_capacity(400, 0, s3, "Iron Ore") == 300  # safety: only what fits


def test_chunk_request_is_clamped_to_remaining_near_400():
    c = FakeClient()
    p = Planner(client=c)
    p.tool_sequence_done = True
    p.mining_hand_ready = True
    t = iron_task(p)
    s = make_state([100, 100, 100, 86])  # 386
    assert p._run_stack_mining_task(t, s, inventory_counts(s)) is False
    assert mines(c) and mines(c)[-1][2] == 14  # 400 - 386, not a fixed 50
    assert mines(c)[-1][2] <= MINE_REQUEST_CHUNK


def test_stack_task_stops_at_400_and_not_at_186_200_or_250():
    c = FakeClient()
    p = Planner(client=c)
    p.tool_sequence_done = True
    p.mining_hand_ready = True
    t = iron_task(p)
    for stacks in ([100, 86], [100, 100], [100, 100, 50]):
        s = make_state(stacks)
        assert p._run_stack_mining_task(t, s, inventory_counts(s)) is False
    s = make_state([100, 100, 100, 100])
    assert p._run_stack_mining_task(t, s, inventory_counts(s)) is True
    assert t.amount == 400


def test_mining_in_progress_at_400_requests_chisel_stop():
    c = FakeClient()
    p = Planner(client=c)
    t = iron_task(p)
    s = make_state([100, 100, 100, 100], is_mining=True, mining_node_id="BP_ResourceNode580")
    p._run_stack_mining_task(t, s, inventory_counts(s))
    assert ("/api/physical/mine/stop", {}) in c.calls
    assert ("/api/input/key", {"key": "E", "action": "release"}) in c.calls
    assert not mines(c)


def test_stack_mining_not_abandoned_after_80_attempts():
    c = FakeClient()
    p = Planner(client=c)
    p.tool_sequence_done = True
    p.mining_hand_ready = True
    t = iron_task(p)
    t.attempts = 85
    s = make_state([100, 86])  # 186: the live early stop
    assert p.run_task(t, s) is False
    assert mines(c)


def test_restart_after_pause_clamps_chunk_to_remaining():
    c = FakeClient()
    p = Planner(client=c)
    t = iron_task(p)
    t.amount, t.stack_aligned = 400, True
    assert p._restart_chunk_amount(make_state([100, 100, 100, 90]), "Iron Ore") == 10
    assert p._restart_chunk_amount(make_state([100, 50]), "Iron Ore") == MINE_REQUEST_CHUNK


# ---------------------------------------------------------------- equip sequence
def test_xeno_zapper_equipped_then_holstered_before_first_mine():
    c = FakeClient()
    p = Planner(client=c)
    t = iron_task(p)
    s = make_state([100, 86])
    p._run_stack_mining_task(t, s, inventory_counts(s))
    assert p.tool_sequence_log[:2] == ["equip_xeno_zapper", "holster_to_chisel"]
    ks = keys(c)
    assert ks.index("1") < ks.index("H")
    order = [c_.__repr__() for c_ in c.calls]
    h_idx = next(i for i, x in enumerate(c.calls) if x[0] == "/api/input/key" and x[1]["key"] == "H")
    m_idx = next(i for i, x in enumerate(c.calls) if x[0] == "mine")
    assert h_idx < m_idx, order


def test_weapon_in_hand_blocks_mining_and_holsters():
    c = FakeClient()
    p = Planner(client=c)
    p.tool_sequence_done = True
    p.mining_hand_ready = True
    t = iron_task(p)
    s = make_state([100, 86])
    s["pioneer"]["equipped_equipment"] = "Xeno-Zapper"
    assert p._run_stack_mining_task(t, s, inventory_counts(s)) is False
    assert not mines(c)
    assert "H" in keys(c)
    s2 = make_state([100, 86])
    s2["pioneer"]["equipped_equipment"] = ""  # holstered: chisel-ready
    p._run_stack_mining_task(t, s2, inventory_counts(s2))
    assert mines(c)


def test_sequence_runs_once_not_every_chunk():
    c = FakeClient()
    p = Planner(client=c)
    t = iron_task(p)
    for _ in range(3):
        s = make_state([100, 86])
        p._run_stack_mining_task(t, s, inventory_counts(s))
    assert keys(c).count("H") == 1
    assert keys(c).count("1") == 1
