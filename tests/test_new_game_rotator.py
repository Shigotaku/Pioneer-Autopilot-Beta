"""Tests for agent.new_game_rotator (biome rotation, persistence, click plans, death watcher)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent import new_game_rotator as ngr
from agent.new_game_rotator import (
    BIOME_ORDER,
    BiomeRotator,
    DeathResetWatcher,
    main,
    run_ui_new_game,
)


class FakeInput:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def click(self, x, y):
        self.calls.append(("click", x, y))

    def select_all(self):
        self.calls.append(("select_all",))

    def type_text(self, text):
        self.calls.append(("type", text))


@pytest.fixture
def rot(tmp_path):
    return BiomeRotator(tmp_path / "state" / "biome_rotation.json")


# --- rotation -------------------------------------------------------------------

def test_biome_order():
    assert BIOME_ORDER == ("grass_fields", "rocky_desert", "northern_forest", "dune_desert")


def test_fresh_state_starts_at_grass_fields(rot):
    nxt = rot.peek_next()
    assert nxt["biome"] == "grass_fields"
    assert nxt["index"] == 0
    assert nxt["session_name"] == "Autopilot_GrassFields_1"
    assert nxt["enabled"] is False
    assert not rot.state_path.exists()  # peek does not write


def test_full_rotation_and_wraparound(rot):
    seen = []
    for _ in range(9):
        seen.append(rot.peek_next()["biome"])
        rot.advance(outcome="death")
    assert seen == [
        "grass_fields", "rocky_desert", "northern_forest", "dune_desert",
        "grass_fields", "rocky_desert", "northern_forest", "dune_desert",
        "grass_fields",
    ]
    st = rot.load()
    assert st["next_index"] == 1
    assert [h["biome"] for h in st["history"]] == seen
    assert [h["run_number"] for h in st["history"]] == list(range(1, 10))


def test_advance_records_history_fields(rot):
    entry = rot.advance(outcome="death", timestamp="2026-12-19T21:00:00+00:00")
    assert entry == {
        "timestamp": "2026-12-19T21:00:00+00:00",
        "biome": "grass_fields",
        "session_name": "Autopilot_GrassFields_1",
        "outcome": "death",
        "run_number": 1,
    }
    e2 = rot.advance(outcome="manual")
    assert e2["biome"] == "rocky_desert" and e2["outcome"] == "manual"
    assert "T" in e2["timestamp"]


def test_peek_does_not_advance(rot):
    a, b = rot.peek_next(), rot.peek_next()
    assert a == b and rot.load()["next_index"] == 0


# --- persistence ----------------------------------------------------------------

def test_persistence_across_instances(tmp_path):
    p = tmp_path / "biome_rotation.json"
    r1 = BiomeRotator(p)
    r1.advance()
    r1.set_enabled(True)
    r2 = BiomeRotator(p)
    assert r2.peek_next()["biome"] == "rocky_desert"
    assert r2.enabled is True
    data = json.loads(p.read_text(encoding="utf-8"))
    assert set(data) >= {"next_index", "history", "enabled"}


def test_atomic_write_leaves_no_temp_files(rot):
    for _ in range(3):
        rot.advance()
    files = sorted(x.name for x in rot.state_path.parent.iterdir())
    assert files == ["biome_rotation.json"]
    json.loads(rot.state_path.read_text(encoding="utf-8"))


def test_failed_write_keeps_previous_state(rot, monkeypatch):
    rot.advance()
    before = rot.state_path.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ngr.os, "replace", boom)
    with pytest.raises(OSError):
        rot.advance()
    assert rot.state_path.read_text(encoding="utf-8") == before
    assert sorted(x.name for x in rot.state_path.parent.iterdir()) == ["biome_rotation.json"]


def test_corrupt_state_falls_back_to_defaults(rot):
    rot.state_path.parent.mkdir(parents=True)
    rot.state_path.write_text("{not json", encoding="utf-8")
    assert rot.load() == {"next_index": 0, "history": [], "enabled": False}
    rot.state_path.write_text(json.dumps({"next_index": "x", "history": "nope"}), encoding="utf-8")
    assert rot.peek_next()["biome"] == "grass_fields"


def test_out_of_range_index_wraps(rot):
    rot.state_path.parent.mkdir(parents=True)
    rot.state_path.write_text(json.dumps({"next_index": 6, "history": [], "enabled": False}), encoding="utf-8")
    assert rot.peek_next()["biome"] == "northern_forest"


def test_enable_disable_preserves_rotation(rot):
    rot.advance()
    rot.set_enabled(True)
    assert rot.enabled
    rot.set_enabled(False)
    assert not rot.enabled
    assert rot.peek_next()["biome"] == "rocky_desert"


# --- session names --------------------------------------------------------------

def test_session_names():
    assert BiomeRotator.build_session_name("rocky_desert", 2) == "Autopilot_RockyDesert_2"
    assert BiomeRotator.build_session_name("grass_fields", 1) == "Autopilot_GrassFields_1"
    assert BiomeRotator.build_session_name("northern_forest", 3) == "Autopilot_NorthernForest_3"
    assert BiomeRotator.build_session_name("dune_desert", 4) == "Autopilot_DuneDesert_4"
    with pytest.raises(ValueError):
        BiomeRotator.build_session_name("swamp", 1)


def test_second_cycle_session_numbers_continue(rot):
    for _ in range(5):
        rot.advance()
    assert rot.peek_next()["session_name"] == "Autopilot_RockyDesert_6"


# --- click plans ----------------------------------------------------------------

def test_click_plan_1920x1080_defaults(rot):
    plan = rot.get_click_plan(1920, 1080)
    assert [s["action"] for s in plan] == ["click", "click", "click", "select_all", "type", "leave_unchecked", "click", "confirm"]
    assert [s["target"] for s in plan] == [
        "new_game", "biome_card_0", "session_name", "session_name", "session_name", "skip_intro", "start_game", "confirm_dialog"]
    coords = {s["target"]: (s["x"], s["y"]) for s in plan if s["action"] == "click"}
    assert coords == {
        "new_game": (120, 182),
        "biome_card_0": (748, 330),
        "session_name": (1160, 666),
        "start_game": (1160, 805),
    }
    assert plan[4]["text"] == "Autopilot_GrassFields_1"


def test_click_plan_follows_rotation_cards(rot):
    targets = []
    for _ in range(5):
        plan = rot.get_click_plan(1920, 1080)
        targets.append((plan[1]["target"], plan[1]["x"], plan[1]["label"]))
        rot.advance()
    assert targets == [
        ("biome_card_0", 748, "Grass Fields"),
        ("biome_card_1", 1023, "Rocky Desert"),
        ("biome_card_2", 1298, "Northern Forest"),
        ("biome_card_3", 1573, "Dune Desert"),
        ("biome_card_0", 748, "Grass Fields"),
    ]


INITIAL_INDEX_FOR = {"grass_fields": 0, "rocky_desert": 1, "northern_forest": 2, "dune_desert": 3}


@pytest.mark.parametrize("w,h", [(1920, 1080), (2560, 1440), (1280, 720), (3840, 2160), (1600, 900), (1366, 768)])
def test_click_plan_scales_with_resolution(rot, w, h):
    base = rot.get_click_plan(1920, 1080)
    scaled = rot.get_click_plan(w, h)
    for b, s in zip(base, scaled):
        if b["action"] != "click":
            continue
        assert s["rx"] == b["rx"] and s["ry"] == b["ry"]
        assert s["x"] == round(b["rx"] * w)
        assert s["y"] == round(b["ry"] * h)
        assert 0 <= s["x"] < w and 0 <= s["y"] < h
        assert abs(s["x"] - b["x"] * w / 1920) <= 1
        assert abs(s["y"] - b["y"] * h / 1080) <= 1


def test_click_plan_specific_biome_and_name(rot):
    plan = rot.get_click_plan(1920, 1080, biome="dune_desert", session_name="Custom_1")
    assert plan[1]["target"] == "biome_card_3"
    assert plan[4]["text"] == "Custom_1"
    assert rot.peek_next()["biome"] == "grass_fields"  # planning never advances
    with pytest.raises(ValueError):
        rot.get_click_plan(1920, 1080, biome="ocean")
    with pytest.raises(ValueError):
        rot.get_click_plan(0, 1080)


# --- dry-run safety -------------------------------------------------------------

def test_dry_run_default_sends_no_input(rot, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("input backend must not be created in dry run")

    monkeypatch.setattr(ngr, "_WindowsInput", forbidden)
    monkeypatch.setattr(ngr, "foreground_is_satisfactory", forbidden)
    res = run_ui_new_game(rot.get_click_plan(1920, 1080))
    assert res["executed"] is False and res["dry_run"] is True
    assert len(res["steps"]) == 8
    assert res["steps"][0] == "click new_game at (120, 182)"


def test_non_windows_execute_sends_no_input(rot, monkeypatch):
    monkeypatch.setattr(ngr.sys, "platform", "linux")
    res = run_ui_new_game(rot.get_click_plan(), dry_run=False)
    assert res["executed"] is False and "not Windows" in res["reason"]


def test_execute_with_fake_backend_runs_all_steps(rot):
    fake = FakeInput()
    res = run_ui_new_game(rot.get_click_plan(1920, 1080), dry_run=False,
                          foreground_check=lambda: True, input_backend=fake, sleep=lambda s: None)
    assert res["executed"] is True
    assert fake.calls == [
        ("click", 120, 182), ("click", 748, 330), ("click", 1160, 666),
        ("select_all",), ("type", "Autopilot_GrassFields_1"),
        ("click", 1160, 805),  # Skip Intro deliberately not clicked
    ]


def test_execute_stops_when_satisfactory_not_foreground(rot):
    fake = FakeInput()
    checks = iter([True, True, False])
    res = run_ui_new_game(rot.get_click_plan(), dry_run=False,
                          foreground_check=lambda: next(checks), input_backend=fake, sleep=lambda s: None)
    assert res["executed"] is False
    assert len(fake.calls) == 2
    assert "foreground" in res["reason"]


# --- DeathResetWatcher ----------------------------------------------------------

ALIVE = {"pioneer": {"health": 80.0, "is_dead": False}}
DEAD = {"pioneer": {"health": 0.0, "is_dead": True}}
DEAD_HP_ONLY = {"pioneer": {"health": 0}}


def test_watcher_disabled_leaves_respawn_alone(rot):
    calls = []
    w = DeathResetWatcher(rot, on_rotate=calls.append)
    assert w.observe(ALIVE, now=0) == "none"
    assert w.observe(DEAD, now=1) == "respawn"
    assert w.observe(DEAD, now=2) == "none"  # same death, latched
    assert calls == []
    assert rot.load()["history"] == [] and rot.peek_next()["biome"] == "grass_fields"


def test_watcher_enabled_rotates_and_calls_callback(rot):
    rot.set_enabled(True)
    calls = []
    w = DeathResetWatcher(rot, on_rotate=calls.append)
    assert w.observe(DEAD_HP_ONLY, now=1) == "rotate"
    assert len(calls) == 1
    assert calls[0]["biome"] == "rocky_desert"
    hist = rot.load()["history"]
    assert hist[-1]["biome"] == "grass_fields" and hist[-1]["outcome"] == "death"


def test_watcher_override_flag(rot):
    w = DeathResetWatcher(rot, stress_test_rotate_on_death=True)  # persisted flag is False
    assert w.observe(DEAD, now=1) == "rotate"
    rot.set_enabled(True)
    w2 = DeathResetWatcher(rot, stress_test_rotate_on_death=False)
    assert w2.observe(DEAD, now=1) == "respawn"


def test_watcher_full_cycle_across_deaths(rot):
    rot.set_enabled(True)
    got = []
    w = DeathResetWatcher(rot, cooldown=10, on_rotate=lambda n: got.append(n["biome"]))
    t = 0.0
    for _ in range(5):
        w.observe(ALIVE, now=t)
        t += 5
        assert w.observe(DEAD, now=t) == "rotate"
        t += 60
    assert got == ["rocky_desert", "northern_forest", "dune_desert", "grass_fields", "rocky_desert"]


def test_watcher_cooldown_blocks_rapid_retriggers(rot):
    w = DeathResetWatcher(rot, cooldown=20)
    assert w.observe(DEAD, now=0) == "respawn"
    assert w.observe(ALIVE, now=1) == "none"
    assert w.observe(DEAD, now=5) == "none"  # alive again but still inside cooldown
    assert w.observe(ALIVE, now=6) == "none"
    assert w.observe(DEAD, now=25) == "respawn"


def test_watcher_alive_is_none(rot):
    rot.set_enabled(True)
    w = DeathResetWatcher(rot)
    assert w.observe(ALIVE, now=0) == "none"
    assert w.observe({}, now=1) == "none"
    assert w.observe({"pioneer": {"is_alive": False}}, now=2) == "rotate"


# --- CLI ------------------------------------------------------------------------

def test_cli_status_next_and_flags(rot, capsys):
    s = str(rot.state_path)
    assert main(["--state", s, "--status"]) == 0
    out = capsys.readouterr().out
    assert "Grass Fields" in out and "enabled: False" in out
    assert main(["--state", s, "--enable-stress-test"]) == 0
    assert rot.enabled is True
    assert main(["--state", s, "--disable-stress-test"]) == 0
    assert rot.enabled is False
    assert main(["--state", s, "--next", "--json"]) == 0
    assert '"session_name": "Autopilot_GrassFields_1"' in capsys.readouterr().out


def test_cli_next_json(rot, capsys):
    rot.advance()
    assert main(["--state", str(rot.state_path), "--next", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["biome"] == "rocky_desert" and data["session_name"] == "Autopilot_RockyDesert_2"


def test_cli_default_is_dry_run(rot, capsys, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("CLI default must not send input")

    monkeypatch.setattr(ngr, "_WindowsInput", forbidden)
    assert main(["--state", str(rot.state_path), "--screen", "1920x1080"]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "dry run; no input sent" in out
    assert rot.load()["history"] == []


def test_cli_dry_run_scaled(rot, capsys):
    assert main(["--state", str(rot.state_path), "--dry-run", "--screen", "2560x1440",
                 "--biome", "northern_forest", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    card = data["plan"][1]
    assert card["target"] == "biome_card_2"
    assert (card["x"], card["y"]) == (round(1298 / 1920 * 2560), round(330 / 1080 * 1440))
    assert data["result"]["dry_run"] is True


def test_cli_advance(rot, capsys):
    assert main(["--state", str(rot.state_path), "--advance", "quit"]) == 0
    assert rot.load()["history"][0]["outcome"] == "quit"
    assert rot.peek_next()["biome"] == "rocky_desert"


# --- Skip Intro must stay unchecked (Sora: natural progression, no Tier 1 unlocks) ---

FORBIDDEN_TARGETS = {"skip_intro", "mod_savegame_settings", "game_modes", "creative_mode", "unlock_all"}


@pytest.mark.parametrize("biome", list(BIOME_ORDER))
def test_plan_never_clicks_skip_intro(rot, biome):
    plan = rot.get_click_plan(1920, 1080, biome=biome)
    clicks = [s["target"] for s in plan if s["action"] == "click"]
    assert not (set(clicks) & FORBIDDEN_TARGETS)
    assert all(s["target"] not in FORBIDDEN_TARGETS for s in plan if s["action"] != "leave_unchecked")
    skip = [s for s in plan if s["target"] == "skip_intro"]
    assert len(skip) == 1 and skip[0]["action"] == "leave_unchecked"
    assert "UNCHECKED" in skip[0]["note"]


def test_execute_never_clicks_skip_intro_checkbox(rot):
    fake = FakeInput()
    for biome in BIOME_ORDER:
        run_ui_new_game(rot.get_click_plan(1920, 1080, biome=biome), dry_run=False,
                        foreground_check=lambda: True, input_backend=fake, sleep=lambda s: None)
    clicked = {(c[1], c[2]) for c in fake.calls if c[0] == "click"}
    assert (909, 744) not in clicked  # Skip Intro checkbox position
    assert len([c for c in fake.calls if c[0] == "click"]) == 4 * len(BIOME_ORDER)


def test_dry_run_reports_skip_intro_left_unchecked(rot):
    res = run_ui_new_game(rot.get_click_plan(1920, 1080))
    assert "leave skip_intro unchecked (no click)" in res["steps"]


def test_cli_dry_run_shows_skip_intro_unchecked(rot, capsys):
    assert main(["--state", str(rot.state_path), "--dry-run", "--screen", "1920x1080"]) == 0
    assert "leave skip_intro UNCHECKED" in capsys.readouterr().out


# --- Confirm + in-game cutscene skip + post-spawn starter check ---------------------

class FakeCutsceneInput(FakeInput):
    def press_enter(self):
        self.calls.append(("enter",))

    def hold_space(self, seconds):
        self.calls.append(("hold_space", seconds))


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += float(s)


def _state(items, onboarding="intro", present=True):
    return {"onboarding_step": onboarding,
            "pioneer": {"present": present, "inventory": [{"item": n, "amount": a} for n, a in items]}}


def test_plan_has_confirm_after_start_game(rot):
    plan = rot.get_click_plan(1920, 1080)
    assert [s["action"] for s in plan][-3:] == ["leave_unchecked", "click", "confirm"]
    assert plan[-2]["target"] == "start_game" and plan[-1]["target"] == "confirm_dialog"


def test_post_start_plan_order(rot):
    post = rot.get_post_start_plan()
    assert [s["action"] for s in post] == ["skip_cutscene", "verify_starter"]
    assert post[0]["key"] == "space"
    assert [s["action"] for s in rot.get_post_start_plan(skip_cutscene=False)] == ["verify_starter"]


def test_execute_sends_confirm_enter_but_never_skip_intro(rot):
    fake = FakeCutsceneInput()
    run_ui_new_game(rot.get_click_plan(1920, 1080), dry_run=False,
                    foreground_check=lambda: True, input_backend=fake, sleep=lambda s: None)
    assert fake.calls[-2:] == [("click", 1160, 805), ("enter",)]
    assert ("click", 909, 744) not in fake.calls


def test_skip_cutscene_dry_run_sends_nothing(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("no input in dry run")

    monkeypatch.setattr(ngr, "_WindowsInput", forbidden)
    res = ngr.skip_cutscene()
    assert res["executed"] is False and res["dry_run"] is True


def test_skip_cutscene_waits_for_intro_then_holds_space():
    fake = FakeCutsceneInput()
    clk = FakeClock()
    samples = iter([None, {"onboarding_step": "unknown"}, {"onboarding_step": "intro"}])
    last = {}

    def fetch():
        try:
            last["s"] = next(samples)
        except StopIteration:
            pass
        return last.get("s")

    res = ngr.skip_cutscene(dry_run=False, state_fetcher=fetch, foreground_check=lambda: True,
                            input_backend=fake, sleep=clk.sleep, clock=clk)
    assert res["executed"] is True
    assert fake.calls == [("hold_space", ngr.CUTSCENE_HOLD_S)]
    assert "onboarding_step=intro" in res["reason"]


def test_skip_cutscene_falls_back_to_timed_wait_without_api():
    fake = FakeCutsceneInput()
    clk = FakeClock()
    res = ngr.skip_cutscene(dry_run=False, state_fetcher=lambda: None, foreground_check=lambda: True,
                            input_backend=fake, sleep=clk.sleep, clock=clk)
    assert res["executed"] is True and fake.calls == [("hold_space", ngr.CUTSCENE_HOLD_S)]
    assert clk.t >= ngr.CUTSCENE_WAIT_S


def test_skip_cutscene_requires_foreground():
    fake = FakeCutsceneInput()
    clk = FakeClock()
    res = ngr.skip_cutscene(dry_run=False, foreground_check=lambda: False, input_backend=fake,
                            sleep=clk.sleep, clock=clk)
    assert res["executed"] is False and fake.calls == []


def test_skip_cutscene_never_sends_escape_or_clicks():
    fake = FakeCutsceneInput()
    clk = FakeClock()
    ngr.skip_cutscene(dry_run=False, foreground_check=lambda: True, input_backend=fake,
                      sleep=clk.sleep, clock=clk)
    assert all(c[0] == "hold_space" for c in fake.calls)


@pytest.mark.parametrize("items", [[], [("Xeno-Zapper", 1)], [("HUB Parts", 1)],
                                   [("Xeno-Zapper", 1), ("HUB Parts", 1)]])
def test_clean_tier0_spawn(items):
    res = ngr.check_clean_starter(_state(items))
    assert res["clean_starter"] is True and res["unexpected_items"] == []


def test_clean_spawn_with_descriptor_class_names():
    st = {"pioneer": {"present": True, "inventory": [{"item": "", "class": "Desc_StunSpear_C", "amount": 1}]}}
    assert ngr.check_clean_starter(st)["clean_starter"] is True


@pytest.mark.parametrize("tier1", ["Portable Miner", "Iron Plate", "Concrete", "Iron Rod", "Wire", "Cable",
                                   "Reinforced Iron Plate"])
def test_dirty_tier1_skip_intro_spawn(tier1):
    res = ngr.check_clean_starter(_state([("Xeno-Zapper", 1), (tier1, 10)], onboarding="completed"))
    assert res["clean_starter"] is False
    assert tier1 in res["unexpected_items"]
    assert "Tier 1" in res["reason"]


def test_dirty_full_tier1_bundle_lists_all():
    bundle = ["Portable Miner", "Iron Plate", "Iron Rod", "Wire", "Cable", "Concrete"]
    res = ngr.check_clean_starter(_state([("Xeno-Zapper", 1)] + [(b, 5) for b in bundle]))
    assert res["clean_starter"] is False
    assert res["unexpected_items"] == bundle


def test_missing_state_is_not_clean():
    assert ngr.check_clean_starter(None)["clean_starter"] is False
    assert ngr.check_clean_starter({"pioneer": {"present": True}})["clean_starter"] is False


def test_verify_waits_for_spawn_then_checks():
    clk = FakeClock()
    seq = iter([{"pioneer": {"present": False}}, {"pioneer": {"present": False}},
                _state([("Xeno-Zapper", 1)])])
    res = ngr.verify_starter_after_spawn(lambda: next(seq), sleep=clk.sleep, clock=clk)
    assert res["clean_starter"] is True


def test_cli_check_starter_exit_codes(rot, monkeypatch, capsys):
    monkeypatch.setattr(ngr, "fetch_api_state", lambda *a, **k: _state([("Xeno-Zapper", 1)]))
    assert main(["--state", str(rot.state_path), "--check-starter"]) == 0
    assert "clean_starter=True" in capsys.readouterr().out
    monkeypatch.setattr(ngr, "fetch_api_state",
                        lambda *a, **k: _state([("Xeno-Zapper", 1), ("Iron Plate", 20)]))
    assert main(["--state", str(rot.state_path), "--check-starter"]) == 3
    out = capsys.readouterr().out
    assert "clean_starter=False" in out and "Iron Plate" in out


def test_cli_dry_run_lists_cutscene_and_verify_without_api(rot, monkeypatch, capsys):
    def forbidden(*a, **k):
        raise AssertionError("dry run must not touch input or API")

    monkeypatch.setattr(ngr, "_WindowsInput", forbidden)
    monkeypatch.setattr(ngr, "fetch_api_state", forbidden)
    assert main(["--state", str(rot.state_path), "--dry-run", "--screen", "1920x1080"]) == 0
    out = capsys.readouterr().out
    assert "leave skip_intro UNCHECKED" in out
    assert "press Enter" in out
    assert "skip_cutscene: hold Space" in out
    assert "verify_starter" in out
