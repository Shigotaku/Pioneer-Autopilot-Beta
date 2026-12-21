"""Combat hotbar + self-pause fixes (live bugs 2026-12-19 ~9:58 PM CT).

1. Keys 1-0 are Satisfactory's Build Gun hotbar shortcuts. Combat pressed "hotbar 1" to equip the
   Xeno-Zapper, which opened a build hologram mid-fight (swings 0 while an Alpha Hog attacked).
2. The Defender's own combat movement keys tripped the mod's "Manual movement input detected"
   auto-pause, freezing the pioneer in front of the hostile.
"""

from __future__ import annotations

from agent.defender import CombatController, DefenderAgent
from agent.planner import Planner
from agent.shared_memory import SharedMemory

BUILD_KEYS = {str(d) for d in range(10)} | {"One", "Two", "NumPadOne", "NumPadZero"}


class FakeClient:
    def __init__(self, equip_mode="ok"):
        self.equip_mode = equip_mode  # "ok" | "missing" (404) | "refused"
        self.keys: list[tuple[str, str]] = []
        self.calls: list[tuple[str, dict]] = []

    def _request(self, method, path, json=None, params=None):
        body = dict(json or {})
        self.calls.append((path, body))
        if path == "/api/input/key":
            self.keys.append((body["key"], body["action"]))
            return {"ok": True}
        if path == "/api/physical/equip_hand":
            if self.equip_mode == "missing":
                return {"ok": False, "status_code": 404, "error": "route_handler_not_found"}
            if self.equip_mode == "refused":
                return {"ok": False, "status_code": 404, "reason": "item_not_in_inventory"}
            return {"ok": True, "equipped": body.get("item"), "confirmed_in_hand": True}
        return {"ok": True}

    def autopilot(self, action="status", **kw):
        self.calls.append(("autopilot:" + action, dict(kw)))
        return {"ok": True}

    def look(self, *a, **kw):
        return {"ok": True}

    def move(self, *a, **kw):
        return {"ok": True}

    def pressed_build_keys(self):
        return [k for k, _ in self.keys if k in BUILD_KEYS or k.lower().startswith("numpad")]

    def autopilot_bodies(self):
        return [b for p, b in self.calls if p == "/api/autopilot"]


def st(hp=100.0, t=100.0, hostiles=None, build_gun=False, paused=False, reason="", **pioneer_extra):
    p = {
        "present": True,
        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
        "rotation": {"pitch": 0.0, "yaw": 0.0, "roll": 0.0},
        "health": hp,
        "max_health": 100.0,
        "inventory": [{"item": "Xeno-Zapper", "amount": 1}],
    }
    p.update(pioneer_extra)
    s = {
        "ok": True,
        "game_time_seconds": t,
        "autopilot_paused": paused,
        "pause_reason": reason,
        "build_gun_equipped": build_gun,
        "is_mining": False,
        "movement": {"status": "moving", "has_target": True},
        "pioneer": p,
    }
    if hostiles is not None:
        s["hostiles"] = hostiles
    return s


def hog(dx=500.0):
    return {"id": "Char_AlphaHog_1", "type": "Alpha Hog", "position": {"x": dx, "y": 0.0, "z": 0.0},
            "hostile": True, "alive": True}


def defender(client):
    return DefenderAgent(client=client, memory=SharedMemory())


# ------------------------------------------------------------------ (a) hotbar
def test_combat_equips_zapper_via_equip_hand_and_never_presses_build_hotbar_keys():
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(hostiles=[hog(5000.0)]))
    res = d.combat_tick(st(t=101.5, hostiles=[hog()]))
    assert res.active and res.started
    assert ("/api/physical/equip_hand", {"item": "Xeno-Zapper"}) in c.calls
    for i, tt in enumerate((103.0, 104.5, 106.0)):
        d.combat_tick(st(t=tt, hp=90.0 - 5 * i, hostiles=[hog(300.0)]))
    assert c.pressed_build_keys() == []
    assert c.keys.count(("LeftMouseButton", "tap")) >= 1


def test_combat_dismisses_build_gun_hologram_with_equip_hand_hook():
    c = FakeClient()
    d = defender(c)
    # Build Gun hologram open when the Alpha Hog shows up (the old "hotbar 1" bug state)
    res = d.combat_tick(st(hostiles=[hog()], build_gun=True))
    assert res.active
    assert ("/api/physical/equip_hand", {"item": "Xeno-Zapper"}) in c.calls  # hook unequips the Build Gun
    assert c.pressed_build_keys() == []


def test_combat_right_clicks_build_gun_away_when_no_equip_hook_and_unholsters():
    c = FakeClient(equip_mode="missing")
    d = defender(c)
    res = d.combat_tick(st(hostiles=[hog()], build_gun=True, hands_holstered=True))
    assert res.active
    assert ("RightMouseButton", "tap") in c.keys  # cancel the hologram, no 1-0
    assert ("H", "tap") in c.keys  # holster toggle brings the hand equipment back out
    assert c.pressed_build_keys() == []
    # mid-fight the Build Gun comes out again: dismissed again, still no hotbar keys
    d.combat_tick(st(t=101.5, hp=90.0, hostiles=[hog(300.0)], build_gun=True))
    assert c.keys.count(("RightMouseButton", "tap")) >= 2
    assert c.pressed_build_keys() == []


def test_combat_key_guard_refuses_every_build_hotbar_key():
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(hostiles=[]))
    cc: CombatController = d.combat
    for k in ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0", "One", "NumPadFive"]:
        cc._key(k, "tap")
    assert c.keys == []
    cc._key("H", "tap")
    assert c.keys == [("H", "tap")]


def test_preemptive_evade_hit_switches_to_defense_without_hotbar_key():
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(hostiles=[]))
    cc = d.combat
    cc.phase = "evading"
    cc.encounter = {"hp_start": 100.0, "hp_min": 100.0}
    cc.start_t = 100.0
    cc.evade_t = 100.0
    cc.last_hp = 100.0
    d.combat_tick(st(t=101.5, hp=90.0, hostiles=[hog(400.0)]))
    assert ("/api/physical/equip_hand", {"item": "Xeno-Zapper"}) in c.calls
    assert c.pressed_build_keys() == []


def test_builder_cannot_override_defender_while_hostile_engaged():
    c = FakeClient()
    planner = Planner.__new__(Planner)
    planner.client = c
    planner.defender = defender(c)
    planner._believed_mining = False
    planner._session_open = False
    planner._combat_interrupted_mining = False
    planner.self_improver = None
    assert planner._handle_combat(st(hostiles=[hog()])) is True  # tick consumed: builder/tasks wait
    assert planner.defender.in_combat


# ------------------------------------------------------------------ (b) self-pause
def test_combat_suppresses_auto_pause_on_engage_and_restores_on_end():
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(hostiles=[hog(5000.0)]))
    assert {"paused": False, "auto_pause_on_manual_input": False} not in c.autopilot_bodies()
    res = d.combat_tick(st(t=101.5, hostiles=[hog()]))
    assert res.started
    assert {"paused": False, "auto_pause_on_manual_input": False} in c.autopilot_bodies()
    # hostile gone for long enough -> combat ends -> auto-pause restored
    t = 103.0
    for _ in range(12):
        res = d.combat_tick(st(t=t, hp=100.0, hostiles=[]))
        t += 1.5
        if res.finished:
            break
    assert res.finished
    assert {"auto_pause_on_manual_input": True} in c.autopilot_bodies()
    assert not d.combat.pause_guard_active


def test_manual_pause_during_combat_yields_to_sora_and_is_not_resumed_immediately():
    # Changed with the 10 s manual-override handback: a "Manual movement input detected" pause mid-fight
    # is Sora taking over, so combat yields instead of resuming at once; the planner resumes after 10 s idle
    # (tests/test_manual_override_resume.py). Combat's own keys no longer trip it: the guard turns
    # auto_pause_on_manual_input off while fighting.
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(hostiles=[hog(5000.0)]))
    assert d.combat_tick(st(t=101.5, hostiles=[hog()])).started
    planner = Planner.__new__(Planner)
    planner.client = c
    planner.defender = d
    planner._believed_mining = False
    planner._session_open = False
    planner._combat_interrupted_mining = False
    planner.self_improver = None
    before = c.autopilot_bodies().count({"paused": False, "auto_pause_on_manual_input": False})
    swings_before = c.keys.count(("LeftMouseButton", "tap"))
    consumed = planner._handle_combat(st(t=103.0, hp=80.0, hostiles=[hog(300.0)], paused=True,
                                        reason="Manual movement input detected"))
    assert consumed is True
    after = c.autopilot_bodies().count({"paused": False, "auto_pause_on_manual_input": False})
    assert after == before  # not resumed right away: Sora keeps control
    assert c.keys.count(("LeftMouseButton", "tap")) == swings_before  # no swings while she drives
    assert d.in_combat


def test_deliberate_pause_still_stops_combat_and_is_not_resumed():
    c = FakeClient()
    d = defender(c)
    d.combat_tick(st(hostiles=[hog(5000.0)]))
    assert d.combat_tick(st(t=101.5, hostiles=[hog()])).started
    planner = Planner.__new__(Planner)
    planner.client = c
    planner.defender = d
    planner._believed_mining = False
    planner._session_open = False
    n = len(c.autopilot_bodies())
    assert planner._handle_combat(st(t=103.0, hostiles=[hog()], paused=True, reason="api")) is False
    assert not any(b.get("paused") is False for b in c.autopilot_bodies()[n:])
