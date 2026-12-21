"""Defender physical combat tests (live failure 2026-12-19 8:14 PM CT: attacked, lost ~32 HP, kept walking)."""

from __future__ import annotations

import json

import pytest

from agent.defender import DefenderAgent, creature_list_from_state
from agent.planner import Planner
from agent.self_improve import SelfImprover
from agent.shared_memory import SharedMemory


class FakeClient:
    """Records every call; mimics the mod API responses the combat code uses."""

    def __init__(self, states=None):
        self.states = list(states or [])
        self.keys: list[tuple[str, str]] = []
        self.calls: list[tuple[str, tuple, dict]] = []

    def _request(self, method, path, json=None, params=None):
        if path == "/api/input/key":
            self.keys.append((json["key"], json["action"]))
        self.calls.append((path, (), dict(json or {})))
        return {"ok": True}

    def get_state(self, peek=False):
        if len(self.states) > 1:
            return self.states.pop(0)
        return self.states[0]

    def autopilot(self, action="status", **kw):
        self.calls.append(("autopilot", (action,), dict(kw)))
        return {"ok": True}

    def look(self, x=None, y=None, z=None, target_id=None, duration=1.5):
        self.calls.append(("look", (x, y, z), {"target_id": target_id}))
        return {"ok": True}

    def move(self, x, y, z, acceptance_radius=200.0):
        self.calls.append(("move", (x, y, z), {}))
        return {"ok": True}

    def mine(self, *a, **kw):
        self.calls.append(("mine", a, kw))
        return {"ok": True}

    def __getattr__(self, name):
        def any_call(*a, **kw):
            self.calls.append((name, a, kw))
            return {"ok": True}
        return any_call

    def names(self):
        return [c[0] for c in self.calls]


def st(hp=100.0, t=100.0, pos=(-63200.0, 196500.0, -1780.0), mining=False, moving=True, hostiles=None,
       inventory=None):
    s = {
        "ok": True,
        "game_time_seconds": t,
        "autopilot_paused": False,
        "is_mining": mining,
        "mining_node_id": "BP_ResourceNode554" if mining else "",
        "movement": {"status": "moving" if moving else "cancelled", "has_target": moving},
        "pioneer": {
            "present": True,
            "position": {"x": pos[0], "y": pos[1], "z": pos[2]},
            "rotation": {"pitch": 0.0, "yaw": 0.0, "roll": 0.0},
            "health": hp,
            "max_health": 100.0,
            "inventory": inventory if inventory is not None else [{"item": "Iron Ore", "amount": 100}],
        },
        "resource_nodes": [],
    }
    if hostiles is not None:
        s["hostiles"] = hostiles
    return s


def hog(x=-62700.0, y=196500.0, z=-1780.0):
    return {"id": "Char_Hog_1", "type": "Fluffy-tailed Hog", "position": {"x": x, "y": y, "z": z}}


def defender(client):
    return DefenderAgent(client=client, memory=SharedMemory())


def test_hostile_approach_triggers_cancel_equip_zapper_face_and_left_mouse_attacks():
    c = FakeClient()
    d = defender(c)
    assert not d.combat_tick(st(hostiles=[hog(x=-60000.0)])).active  # far away: safe
    res = d.combat_tick(st(t=101.5, hostiles=[hog()]))  # 500cm away
    assert res.active and res.started
    assert ("autopilot", ("cancel",), {}) in c.calls  # interrupt travel without pausing
    assert ("E", "release") in c.keys
    assert ("1", "tap") not in c.keys  # keys 1-0 are Build Gun hotbar shortcuts, never pressed in combat
    assert ("equip_hand", ("Xeno-Zapper",), {}) in c.calls  # Xeno-Zapper via /api/physical/equip_hand
    looks = [x for x in c.calls if x[0] == "look"]
    assert looks and looks[0][1][0] == pytest.approx(-62700.0)  # faced the hostile
    assert c.keys.count(("LeftMouseButton", "tap")) >= 1  # real swing
    # order: interrupt -> equip -> swing
    idx_cancel = c.names().index("autopilot")
    idx_equip = c.names().index("equip_hand")
    idx_swing = c.names().index("/api/input/key", c.calls.index(
        next(x for x in c.calls if x[0] == "/api/input/key" and x[2].get("key") == "LeftMouseButton"
             and x[2].get("action") == "tap")))
    assert idx_equip < idx_swing and idx_cancel >= 0
    # keeps swinging on following ticks while the hostile is there
    before = c.keys.count(("LeftMouseButton", "tap"))
    res = d.combat_tick(st(t=103.0, hp=90.0, hostiles=[hog(x=-63000.0)]))
    assert res.active
    assert c.keys.count(("LeftMouseButton", "tap")) > before
    assert ("H", "tap") not in c.keys  # not holstered mid-fight


def test_hostile_far_closes_to_melee_range_with_grounded_move():
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(hostiles=[]))
    d.combat_tick(st(t=101.5, hostiles=[hog(x=-62000.0)]))  # 1200cm
    moves = [x for x in c.calls if x[0] == "move"]
    assert moves
    gx = moves[-1][1][0]
    assert -63200.0 < gx < -62000.0
    assert abs(gx - (-62000.0)) == pytest.approx(280.0, abs=1.0)


def test_hp_drop_reactive_defense_without_creature_list(capsys):
    c = FakeClient()
    d = defender(c)
    assert not d.combat_tick(st(hp=100.0, t=100.0)).active
    assert not d.combat_tick(st(hp=99.0, t=101.5)).active  # tiny change: not an attack
    res = d.combat_tick(st(hp=68.16, t=103.0))  # live: lost ~32 HP
    assert res.active and res.started
    assert ("1", "tap") not in c.keys
    assert ("equip_hand", ("Xeno-Zapper",), {}) in c.calls
    assert c.keys.count(("LeftMouseButton", "tap")) >= 1
    assert any(x[0] == "look" for x in c.calls)  # sweep to find the unseen attacker
    assert ("A", "tap") in c.keys or ("D", "tap") in c.keys  # strafe evasion
    out = capsys.readouterr().out
    assert "no creature/hostile list" in out


def test_hp_drop_combat_ends_after_calm_then_holsters_H():
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(hp=100.0, t=100.0))
    assert d.combat_tick(st(hp=68.0, t=101.5)).started
    # still taking hits: keep fighting
    assert d.combat_tick(st(hp=60.0, t=103.0)).active
    assert d.combat_tick(st(hp=61.0, t=105.0)).active  # regen, still < calm window
    assert ("H", "tap") not in c.keys
    res = d.combat_tick(st(hp=63.0, t=110.0))
    assert res.finished and not res.active
    assert ("H", "tap") in c.keys
    assert c.keys.index(("H", "tap")) > c.keys.index(("LeftMouseButton", "tap"))
    assert res.encounter["hp_lost"] == pytest.approx(40.0)
    assert res.encounter["outcome"] == "fought_off"
    assert not d.in_combat


def test_hostile_leaves_safe_range_ends_combat_and_holsters():
    c = FakeClient()
    d = defender(c)
    assert not d.combat_tick(st(hostiles=[])).started
    assert d.combat_tick(st(t=101.5, hostiles=[hog()])).started
    res = d.combat_tick(st(t=103.0, hostiles=[hog(x=-59000.0)]))  # 4200cm away
    assert res.finished
    assert c.keys[-1] == ("H", "tap") or ("H", "tap") in c.keys


def test_no_false_trigger_when_safe():
    c = FakeClient()
    d = defender(c)
    for i in range(10):
        hp = 70.0 + i * 1.0  # regenerating
        res = d.combat_tick(st(hp=hp, t=100 + 1.5 * i, hostiles=[]))
        assert not res.active and not res.started
    res = d.combat_tick(st(hp=80.0, t=120.0, hostiles=[hog(x=-50000.0)]))  # hostile far away
    assert not res.active
    assert c.keys == []
    assert not any(x[0] in ("look", "move", "autopilot") for x in c.calls)


def test_critical_hp_without_healing_retreats_then_holsters():
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(hp=60.0, t=100.0))
    assert d.combat_tick(st(hp=40.0, t=101.5)).started
    res = d.combat_tick(st(hp=20.0, t=103.0))
    assert res.active and res.reason == "retreat"
    moves = [x for x in c.calls if x[0] == "move"]
    assert moves and moves[-1][1][0] < -63200.0  # yaw 0 faces +x, retreat goes backwards (-x)
    res = d.combat_tick(st(hp=20.0, t=111.0))
    assert res.finished
    assert res.encounter["outcome"] == "retreated"
    assert ("H", "tap") in c.keys


def _planner(client, tmp_path, monkeypatch):
    monkeypatch.setenv("PIONEER_AGENT_STATE_DIR", str(tmp_path))
    p = Planner(client=client)
    p.self_improver = SelfImprover(state_dir=tmp_path)
    return p


def test_planner_holsters_after_combat_before_resuming_mining(tmp_path, monkeypatch):
    states = [
        st(hp=100.0, t=100.0, mining=True, moving=False),
        st(hp=70.0, t=101.5, mining=True, moving=False),   # attacked while mining
        st(hp=70.0, t=103.0, mining=False, moving=False),
        st(hp=72.0, t=110.0, mining=False, moving=False),  # calm -> combat ends
        st(hp=73.0, t=111.5, mining=False, moving=False),
    ]
    c = FakeClient(states)
    p = _planner(c, tmp_path, monkeypatch)
    p._believed_mining = True
    p.step()
    p.step()
    assert p.defender.in_combat
    assert ("E", "release") in c.keys
    p.step()
    assert p.defender.in_combat
    n_mine_before = c.names().count("mine")
    p.step()  # ends combat
    assert not p.defender.in_combat
    assert ("H", "tap") in c.keys
    holster_idx = max(i for i, k in enumerate(c.keys) if k == ("H", "tap"))
    # mining resumed only after the holster
    assert c.names().count("mine") > n_mine_before
    keys_before_mine = []
    seen_mines = 0
    for call in c.calls:
        if call[0] == "mine":
            seen_mines += 1
            if seen_mines == n_mine_before + 1:
                break
        if call[0] == "/api/input/key":
            keys_before_mine.append((call[2]["key"], call[2]["action"]))
    assert ("H", "tap") in keys_before_mine
    assert holster_idx >= 0
    prof = json.loads((tmp_path / "learned_profile.json").read_text(encoding="utf-8"))
    assert prof["combat_encounters"] and prof["combat_encounters"][-1]["hp_lost"] == pytest.approx(30.0)
    assert prof["danger_zones"] and prof["danger_zones"][0]["encounters"] == 1
    assert prof["depleted_deposits"] == {}  # combat interrupt never marks the node depleted


def test_planner_safe_ticks_do_not_fight(tmp_path, monkeypatch):
    c = FakeClient([st(hp=100.0, t=100.0, moving=False)])
    p = _planner(c, tmp_path, monkeypatch)
    for _ in range(3):
        p.step()
    assert not p.defender.in_combat
    assert ("LeftMouseButton", "tap") not in c.keys
    assert ("1", "tap") not in c.keys


def test_creature_list_detection():
    assert creature_list_from_state(st())[0] is None
    assert creature_list_from_state(st(hostiles=[hog()]))[0] == "hostiles"
