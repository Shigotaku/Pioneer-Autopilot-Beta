"""Preemptive first strike, ThreatScout interrupt, and clean break-off / respawn reset tests."""

from __future__ import annotations

import pytest

from agent import combat_sandbox as cs
from agent.combat_tactic import BASELINE_TACTIC, tactic_from_params
from agent.defender import DefenderAgent
from agent.shared_memory import SharedMemory
from agent.threat_scout import ThreatScout, is_high_threat, watch_list_from_state

PX, PY, PZ = -63200.0, 196500.0, -1780.0


class FakeClient:
    def __init__(self):
        self.keys: list[tuple[str, str]] = []
        self.calls: list[tuple[str, tuple, dict]] = []

    def _request(self, method, path, json=None, params=None):
        if path == "/api/input/key":
            self.keys.append((json["key"], json["action"]))
        self.calls.append((path, (), dict(json or {})))
        return {"ok": True}

    def autopilot(self, action="status", **kw):
        self.calls.append(("autopilot", (action,), dict(kw)))
        return {"ok": True}

    def look(self, x=None, y=None, z=None, target_id=None, duration=1.5):
        self.calls.append(("look", (x, y, z), {"target_id": target_id}))
        return {"ok": True}

    def move(self, x, y, z, acceptance_radius=200.0):
        self.calls.append(("move", (x, y, z), {}))
        return {"ok": True}

    def swings(self):
        return self.keys.count(("LeftMouseButton", "tap"))

    def moves(self):
        return [c for c in self.calls if c[0] == "move"]


def creature(dx=1500.0, dy=0.0, cls="Char_Hog_C", cid="Char_Hog_1", hostile=True, alive=True, **extra):
    """Bridge-schema creature (commit 5e05395): id, class_name, position, distance, alive, hostile."""
    c = {"id": cid, "class_name": cls, "position": {"x": PX + dx, "y": PY + dy, "z": PZ},
         "distance": (dx * dx + dy * dy) ** 0.5, "alive": alive, "is_dead": not alive,
         "hostile": hostile, "passive": not hostile}
    c.update(extra)
    return c


def st(hp=100.0, t=100.0, pos=(PX, PY, PZ), creatures=None, mining=False, dead=False):
    s = {
        "ok": True, "game_time_seconds": t, "autopilot_paused": False, "is_mining": mining,
        "movement": {"status": "moving", "has_target": True},
        "pioneer": {"present": True, "position": {"x": pos[0], "y": pos[1], "z": pos[2]},
                    "rotation": {"pitch": 0.0, "yaw": 0.0, "roll": 0.0},
                    "health": hp, "max_health": 100.0, "inventory": [], "is_dead": dead},
    }
    if creatures is not None:
        s["nearby_creatures"] = creatures
        s["hostiles"] = creatures
    return s


def preemptive_tactic(**kw):
    return BASELINE_TACTIC.with_changes("preemptive_first_strike", preemptive=True, **kw)


def defender(client, tactic=None):
    return DefenderAgent(client=client, memory=SharedMemory(), tactic=tactic or preemptive_tactic())


# ------------------------------------------------------------------ ThreatScout
def test_threat_scout_reads_bridge_schema_and_ignores_passive_and_dead():
    s = st(creatures=[creature(dx=4000.0, cls="Char_SpaceRabbit_C", cid="r", hostile=False),
                      creature(dx=900.0, cid="dead", alive=False),
                      creature(dx=1600.0)])
    field, lst = watch_list_from_state(s)
    assert "nearby_creatures" in field and "hostiles" in field and len(lst) == 3  # merged, de-duplicated
    sight = ThreatScout().scan(s, 1800.0)
    assert sight is not None and sight.creature["id"] == "Char_Hog_1"
    assert sight.distance_cm == pytest.approx(1600.0)
    assert ThreatScout().scan(st(creatures=[creature(dx=2500.0)]), 1800.0) is None  # out of watch range
    assert ThreatScout().scan(st(), 1800.0) is None  # no bridge list at all
    assert is_high_threat(creature(cls="Char_AlphaHog_C")) and is_high_threat(creature(cls="Char_AlphaStinger_C"))
    assert not is_high_threat(creature(cls="Char_Hog_C"))


def test_scout_interrupt_starts_preemptive_strike_before_any_damage():
    c = FakeClient()
    d = defender(c)
    res = d.combat_tick(st(creatures=[creature(dx=1600.0)]), mining_hint=True)
    assert res.active and res.started
    assert ("autopilot", ("cancel",), {}) in c.calls  # interrupted mining/travel without pausing
    assert ("E", "release") in c.keys
    assert ("1", "tap") not in c.keys  # never Build Gun hotbar keys
    assert ("/api/physical/equip_hand", (), {"item": "Xeno-Zapper"}) in c.calls  # Xeno-Zapper equipped
    assert d.combat.encounter["preemptive"] is True
    assert d.combat.encounter["trigger_source"] == "threat_scout"
    assert d.combat.scout.scans >= 1 and d.combat.scout.interrupts == 1
    # flank approach: move goal is not on the straight line pioneer -> creature
    mv = c.moves()
    assert mv and abs(mv[-1][1][1] - PY) > 50.0


def test_preemptive_opening_double_swing_once_in_reach():
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(creatures=[creature(dx=1600.0)]))
    assert c.swings() == 0  # 16 m away: close in, do not swing at empty air
    d.combat_tick(st(t=101.5, creatures=[creature(dx=380.0)]))
    assert c.swings() == 2  # double-swing combo (0.3-0.7 s second swing window)


def test_no_preemptive_without_tactic_flag_or_bridge():
    c = FakeClient()
    d = defender(c, BASELINE_TACTIC)
    assert not d.combat_tick(st(creatures=[creature(dx=1600.0)])).active  # baseline stays reactive at 16 m
    c2 = FakeClient()
    d2 = defender(c2)
    assert not d2.combat_tick(st()).active  # bridge not loaded: nothing to see


def test_low_hp_does_not_pick_fight_and_alpha_goes_around():
    c = FakeClient()
    d = defender(c)  # baseline retreat_hp 35 + margin 15 = gate 50
    res = d.combat_tick(st(hp=40.0, creatures=[creature(dx=1500.0)]))
    # low HP: no preemptive fight and no task interrupt; reactive defense still answers a real hit
    assert not res.active and d.combat.phase == "idle"
    assert ("1", "tap") not in c.keys and c.swings() == 0
    hit = d.combat_tick(st(hp=30.0, t=101.5, creatures=[creature(dx=600.0)]))
    assert hit.active and hit.started
    c2 = FakeClient()
    d2 = defender(c2)
    res2 = d2.combat_tick(st(creatures=[creature(dx=1500.0, cls="Char_AlphaHog_C", cid="a1")]))
    assert res2.active and d2.combat.phase == "evading"
    assert c2.swings() == 0
    # evade ends once the creature is cleared, and it is not re-triggered right away
    end = d2.combat_tick(st(t=103.0, creatures=[creature(dx=3000.0, cls="Char_AlphaHog_C", cid="a1")]))
    assert end.finished and end.encounter["outcome"] == "evaded"
    assert not d2.combat_tick(st(t=104.5, creatures=[creature(dx=1700.0, cls="Char_AlphaHog_C", cid="a1")])).active


# ------------------------------------------------------------------ clean break-off
def _start_retreat_fight_back():
    c = FakeClient()
    tac = BASELINE_TACTIC.with_changes("fb", retreat_fight_back=True, critical_hp=35.0, retreat_seconds=16.0)
    d = defender(c, tac)
    d.combat_tick(st(hp=40.0))
    d.combat_tick(st(hp=30.0, t=101.5))  # HP drop -> engage
    assert d.combat.phase == "fighting"
    d.combat_tick(st(hp=20.0, t=103.0))  # critical -> retreat
    assert d.combat.phase == "retreating"
    return c, d


def test_retreat_fight_back_is_capped_and_retreat_ends_when_no_damage():
    c, d = _start_retreat_fight_back()
    t = 103.0
    ended = None
    for i in range(10):
        t += 1.5
        before = c.swings()
        res = d.combat_tick(st(hp=20.0, t=t))
        if res.finished:
            ended = res
            break
    assert d.combat.retreat_swings <= 4 or ended is not None
    assert ended is not None and ended.encounter["outcome"] == "retreated"
    assert ended.encounter["swings"] <= 4 + 4  # fight swings before retreat + capped burst
    assert "no damage" in ended.reason
    assert ("H", "tap") in c.keys  # holstered


def test_retreat_does_not_swing_when_listed_creature_is_out_of_reach():
    c = FakeClient()
    tac = BASELINE_TACTIC.with_changes("fb", retreat_fight_back=True, critical_hp=35.0)
    d = defender(c, tac)
    d.combat_tick(st(hp=40.0, creatures=[]))
    d.combat_tick(st(hp=30.0, t=101.5, creatures=[creature(dx=400.0)]))
    d.combat_tick(st(hp=20.0, t=103.0, creatures=[creature(dx=400.0)]))
    assert d.combat.phase == "retreating"
    before = c.swings()
    d.combat_tick(st(hp=20.0, t=104.5, creatures=[creature(dx=1500.0)]))
    assert c.swings() == before  # creature 15 m away: no swinging into empty air


def test_fight_disengages_when_creature_dead_or_far_without_damage():
    c = FakeClient()
    d = defender(c, BASELINE_TACTIC)
    d.combat_tick(st(hp=100.0, creatures=[creature(dx=400.0)]))
    d.combat_tick(st(hp=90.0, t=101.5, creatures=[creature(dx=400.0)]))
    assert d.combat.phase == "fighting"
    res = d.combat_tick(st(hp=90.0, t=103.0, creatures=[]))
    assert res.finished and res.encounter["outcome"] == "disengaged"


# ------------------------------------------------------------------ respawn reset
def test_respawn_position_jump_cancels_retreat_immediately():
    c, d = _start_retreat_fight_back()
    before = c.swings()
    res = d.combat_tick(st(hp=30.0, t=105.0, pos=(PX + 20000.0, PY + 9000.0, PZ)))
    assert res.finished and res.encounter["outcome"] == "respawn_reset"
    assert d.combat.phase == "idle"
    assert c.swings() == before
    assert c.keys[-1] == ("H", "tap")
    # next tick at the respawn spot does not re-enter combat from the HP change
    assert not d.combat_tick(st(hp=30.0, t=106.5, pos=(PX + 20100.0, PY + 9000.0, PZ))).active


def test_respawn_hp_jump_from_zero_cancels_combat():
    c = FakeClient()
    d = defender(c, BASELINE_TACTIC)
    d.combat_tick(st(hp=40.0))
    d.combat_tick(st(hp=30.0, t=101.5))
    d.combat_tick(st(hp=0.0, t=103.0))
    res = d.combat_tick(st(hp=30.0, t=104.5))
    assert res.finished and res.encounter["outcome"] == "respawn_reset"


# ------------------------------------------------------------------ sandbox
def test_sandbox_has_preemptive_candidates_and_bridge_scenarios():
    names = [t.name for t in cs.candidate_tactics()]
    assert "preemptive_first_strike" in names
    best = BASELINE_TACTIC.with_changes("survivor_angled_retreat", retreat_hp=50.0)
    names2 = [t.name for t in cs.candidate_tactics(best)]
    assert "preemptive_first_strike+survivor_angled_retreat" in names2
    br = cs.bridge_scenarios(cs.sweep_scenarios())
    assert len(br) == len(cs.sweep_scenarios()) and all(s.expose_creatures for s in br)
    tac = tactic_from_params({"preemptive": True, "retreat_swing_burst": 3})
    assert tac.preemptive and tac.retreat_swing_burst == 3 and tac.clean_disengage


def test_sandbox_bridge_episode_runs_with_preemptive_tactic():
    sc = cs.bridge_scenarios([cs.Scenario("hog", [cs.Spawn("fluffy_tailed_hog", 1500, 300)])])[0]
    r = cs.run_episode(sc, preemptive_tactic(), seed=2)
    assert r.survived


def test_respawn_grace_period_keeps_weapons_holstered_and_suppresses_combat():
    c = FakeClient()
    d = defender(c)  # preemptive tactic, grace 9 s
    d.combat_tick(st(hp=40.0, t=100.0, creatures=[]))
    d.combat_tick(st(hp=0.0, t=101.5, pos=(0.0, 0.0, 0.0), creatures=[], dead=True))
    spot = (PX + 20000.0, PY + 9000.0, PZ)
    # respawn (HP 0 -> 30, position jump): holster, no engagement even with a hostile right there
    d.combat_tick(st(hp=30.0, t=103.0, pos=spot, creatures=[creature(dx=20500.0, dy=9000.0)]))
    assert ("H", "tap") in c.keys
    assert ("1", "tap") not in c.keys and c.swings() == 0
    for i, tt in enumerate((104.5, 106.0, 107.5, 109.0, 110.5)):
        res = d.combat_tick(st(hp=30.0 - 0.0, t=tt, pos=spot, creatures=[creature(dx=20500.0, dy=9000.0)]))
        assert not res.active and d.combat.phase == "idle"
    assert ("1", "tap") not in c.keys and c.swings() == 0
    # grace over (>= 9 s after respawn): ThreatScout may interrupt again
    res = d.combat_tick(st(hp=100.0, t=112.5, pos=spot, creatures=[creature(dx=20900.0, dy=9000.0)]))
    assert res.active and ("/api/physical/equip_hand", (), {"item": "Xeno-Zapper"}) in c.calls


def test_respawn_grace_suppresses_reactive_swinging_after_manual_respawn():
    c = FakeClient()
    d = defender(c, BASELINE_TACTIC)
    d.combat_tick(st(hp=35.0, t=100.0))
    spot = (PX - 30000.0, PY, PZ)
    d.combat_tick(st(hp=31.0, t=101.5, pos=spot))  # manual respawn: position jump > 5000 cm
    res = d.combat_tick(st(hp=21.0, t=103.0, pos=spot))  # hit during grace
    assert not res.active and c.swings() == 0 and ("1", "tap") not in c.keys
    res = d.combat_tick(st(hp=11.0, t=111.0, pos=spot))  # after grace, reactive defense works again
    assert res.active
