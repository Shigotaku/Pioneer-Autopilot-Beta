"""10-second auto-resume after Sora's manual-input override (foundational, missing until now).

Sora's override pauses the autopilot ("Manual movement input detected") correctly, but nothing ever
handed control back: once paused, the pioneer stayed paused indefinitely. Now the planner resumes
autopilot after 10 s with no further manual movement/look, even mid-fight. Explicit /ai pause,
/ai stop and api (Command Center) pauses are never auto-resumed.
"""

from __future__ import annotations

import agent.planner as planner_mod
from agent.defender import DefenderAgent
from agent.planner import Planner
from agent.shared_memory import SharedMemory

MANUAL = "Manual movement input detected"


class FakeClient:
    def __init__(self):
        self.state: dict = {}
        self.bodies: list[dict] = []

    def get_state(self):
        return self.state

    def autopilot_pause_settings(self, paused=None, auto_pause_on_manual_input=None):
        body = {}
        if paused is not None:
            body["paused"] = paused
        if auto_pause_on_manual_input is not None:
            body["auto_pause_on_manual_input"] = auto_pause_on_manual_input
        self.bodies.append(body)
        if paused is False:
            self.state = dict(self.state, autopilot_paused=False, pause_reason="")
        return {"ok": True}

    def _request(self, method, path, json=None, params=None):
        if path == "/api/autopilot":
            return self.autopilot_pause_settings((json or {}).get("paused"),
                                                 (json or {}).get("auto_pause_on_manual_input"))
        return {"ok": True}

    def autopilot(self, action="status", **kw):
        return {"ok": True}

    def load_save(self, name):
        raise AssertionError("no save loads expected")

    def resumed(self):
        return {"paused": False} in self.bodies


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def st(paused=True, reason=MANUAL, x=0.0, yaw=0.0, hostiles=None, t=100.0, hp=100.0):
    s = {
        "ok": True,
        "game_time_seconds": t,
        "autopilot_paused": paused,
        "pause_reason": reason if paused else "",
        "is_mining": False,
        "movement": {"status": "paused", "has_target": False},
        "pioneer": {
            "present": True,
            "position": {"x": x, "y": 0.0, "z": 0.0},
            "rotation": {"pitch": 0.0, "yaw": yaw, "roll": 0.0},
            "health": hp,
            "max_health": 100.0,
            "inventory": [{"item": "Xeno-Zapper", "amount": 1}],
        },
    }
    if hostiles is not None:
        s["hostiles"] = hostiles
    return s


def hog(dx=300.0):
    return {"id": "Char_AlphaHog_1", "type": "Alpha Hog", "position": {"x": dx, "y": 0.0, "z": 0.0},
            "hostile": True, "alive": True}


def setup(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(planner_mod.time, "monotonic", clock)
    c = FakeClient()
    p = Planner(client=c)
    p.self_improver = None
    return c, p, clock


_gt = [100.0]


def tick(c, p, state):
    _gt[0] += 1.0  # game time keeps advancing so the game-stall check does not skip the tick
    state = dict(state, game_time_seconds=_gt[0])
    c.state = state
    p.step()


def test_manual_pause_stays_paused_before_10s(monkeypatch):
    c, p, clock = setup(monkeypatch)
    tick(c, p, st())
    clock.t += 9.9
    tick(c, p, st())
    assert not c.resumed()


def test_manual_pause_resumes_after_10s_idle(monkeypatch):
    c, p, clock = setup(monkeypatch)
    tick(c, p, st())
    clock.t += 10.0
    tick(c, p, st())
    assert c.resumed()


def test_new_manual_movement_or_look_resets_the_10s_timer(monkeypatch):
    c, p, clock = setup(monkeypatch)
    tick(c, p, st())
    clock.t += 8.0
    tick(c, p, st(x=150.0))  # Sora walked
    clock.t += 8.0
    tick(c, p, st(x=150.0))
    assert not c.resumed()  # only 8 s since she moved
    clock.t += 1.0
    tick(c, p, st(x=150.0, yaw=40.0))  # Sora looked around
    clock.t += 9.0
    tick(c, p, st(x=150.0, yaw=40.0))
    assert not c.resumed()
    clock.t += 1.0
    tick(c, p, st(x=150.0, yaw=40.0))
    assert c.resumed()  # 10 s idle since the last look


def test_manual_pause_resumes_after_10s_even_mid_fight(monkeypatch):
    c, p, clock = setup(monkeypatch)
    d = p.defender
    d.combat_tick(st(paused=False, hostiles=[hog(5000.0)]))
    assert d.combat_tick(st(paused=False, t=101.5, hostiles=[hog()])).started
    n = len(c.bodies)
    tick(c, p, st(t=103.0, hp=80.0, hostiles=[hog(300.0)]))
    assert not any(b.get("paused") is False for b in c.bodies[n:])  # combat no longer steals control back
    assert d.in_combat
    clock.t += 9.0
    tick(c, p, st(t=112.0, hp=70.0, hostiles=[hog(300.0)]))
    assert not any(b.get("paused") is False for b in c.bodies[n:])
    clock.t += 1.0
    tick(c, p, st(t=113.0, hp=70.0, hostiles=[hog(300.0)]))
    assert any(b.get("paused") is False for b in c.bodies[n:])


def test_explicit_pauses_never_auto_resume(monkeypatch):
    for reason in ("/ai pause", "/ai stop", "api", "api stop", "api toggle"):
        c, p, clock = setup(monkeypatch)
        tick(c, p, st(reason=reason))
        clock.t += 60.0
        tick(c, p, st(reason=reason))
        assert not c.resumed(), reason
