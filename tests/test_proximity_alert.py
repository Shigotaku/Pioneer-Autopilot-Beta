import sys
import threading
import time
import types
from pathlib import Path

from agent import proximity_alert as pa


def state(*creatures, hp=80):
    return {"pioneer": {"health": hp}, "nearby_creatures": list(creatures), "hostiles": list(creatures)}


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def make_alert(tmp_path=None, capture=None, cooldown=15.0):
    logs, chimes = [], []
    clock = Clock()
    alert = pa.ProximityAlert(cooldown_s=cooldown, chime=lambda: chimes.append(1), capture=capture,
                              log=logs.append, clock=clock, async_chime=False)
    return alert, logs, chimes, clock


def test_close_nonpassive_triggers_log_and_chime():
    alert, logs, chimes, _ = make_alert()
    hit = alert.check(state({"class_name": "Char_Hog_C", "distance": 1800, "state": "Roam", "aggro": 0, "passive": False}))
    assert hit is not None
    assert logs == ["[alert] ENEMY NEAR: Char_Hog_C (18.0m, state=Roam, aggro=0)"]
    assert chimes == [1]


def test_passive_far_and_dead_do_not_trigger():
    alert, logs, _, _ = make_alert()
    assert alert.check(state({"class_name": "Char_LizardDoggo_C", "distance": 500, "passive": True})) is None
    assert alert.check(state({"class_name": "Char_Hog_C", "distance": 9000, "state": "Roam", "aggro": 0, "passive": False})) is None
    assert alert.check(state({"class_name": "Char_Hog_C", "distance": 300, "is_dead": True, "health": 0})) is None
    assert logs == []


def test_aggro_or_alert_state_triggers_beyond_close_range():
    alert, logs, _, _ = make_alert()
    assert alert.check(state({"class_name": "Char_Spitter_C", "distance": 6000, "state": "Roam", "aggro": 12})) is not None
    alert2, _, _, _ = make_alert()
    assert alert2.check(state({"class_name": "Char_Hog_C", "distance": 4000, "state": "Fight", "aggro": 0})) is not None
    alert3, _, _, _ = make_alert()
    assert alert3.check(state({"class_name": "Char_Hog_C", "distance": 4000, "state": "Alert", "targeting_pioneer": True})) is not None


def test_cooldown_suppresses_repeats():
    alert, logs, chimes, clock = make_alert(cooldown=15.0)
    s = state({"class_name": "Char_Hog_C", "distance": 1000, "passive": False})
    assert alert.check(s) is not None
    clock.t += 5
    assert alert.check(s) is None
    clock.t += 11
    assert alert.check(s) is not None
    assert len(logs) == 2 and len(chimes) == 2


def test_dead_pioneer_does_not_alert():
    alert, logs, _, _ = make_alert()
    assert alert.check(state({"class_name": "Char_Hog_C", "distance": 300}, hp=0)) is None
    assert logs == []


def test_chime_uses_winsound_two_tone(monkeypatch):
    calls = []
    fake = types.SimpleNamespace(Beep=lambda f, d: calls.append((f, d)))
    monkeypatch.setitem(sys.modules, "winsound", fake)
    pa.play_chime()
    assert len(calls) == 2 and calls[0][0] != calls[1][0]


class FakeProc:
    def __init__(self):
        self.release = threading.Event()

    def wait(self, timeout=None):
        self.release.wait(timeout or 5)
        return 0

    def kill(self):
        self.release.set()


def test_ffmpeg_capture_single_lock(tmp_path: Path):
    cmds, procs = [], []

    def runner(cmd, **kw):
        cmds.append(cmd)
        p = FakeProc()
        procs.append(p)
        return p

    cap = pa.ScreenCapture(tmp_path / "captures", duration_s=20, ffmpeg="ffmpeg", runner=runner)
    first = cap.start()
    assert first is not None and first.suffix == ".mp4"
    time.sleep(0.05)
    assert cap.busy
    assert cap.start() is None  # second capture blocked while one runs
    procs[0].release.set()
    cap.wait(5)
    assert not cap.busy
    assert "gdigrab" in cmds[0] and "-t" in cmds[0]
    assert cmds[0][cmds[0].index("-t") + 1] == "20.0"
    procs.clear()


def test_screenshot_burst_fallback_bounded(tmp_path: Path):
    shots = []
    cap = pa.ScreenCapture(tmp_path / "captures", duration_s=6, ffmpeg="", screenshotter=lambda p: shots.append(p),
                           burst_interval_s=2.0)
    cap.ffmpeg = None
    folder = cap.start()
    assert folder is not None and folder.suffix == ""
    cap.wait(5)
    assert len(shots) == 3
    assert folder.exists()
    assert not cap.busy


def test_alert_starts_capture(tmp_path: Path):
    shots = []
    cap = pa.ScreenCapture(tmp_path / "captures", duration_s=2, screenshotter=lambda p: shots.append(p), burst_interval_s=2.0)
    cap.ffmpeg = None
    alert, logs, _, _ = make_alert(capture=cap)
    assert alert.check(state({"class_name": "Char_Hog_C", "distance": 900, "passive": False})) is not None
    cap.wait(5)
    assert len(shots) == 1
