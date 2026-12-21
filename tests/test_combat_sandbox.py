"""Headless combat sandbox tests: live-log parsing, Defender-driven simulation, tournament, gated promotion."""

from __future__ import annotations

import json

import pytest

from agent import combat_sandbox as cs
from agent.combat_tactic import BASELINE_TACTIC, load_promoted_tactic, tactic_from_params
from agent.defender import DefenderAgent
from agent.self_improve import SelfImprover
from agent.shared_memory import SharedMemory

LIVE_LOG_EXCERPT = """[tick 5] t=6848.2 pos=(-34982,203308,-3258) move=arrived mining=False paused=False health=proceed task=none
[combat] ENGAGE: HP dropped 10.0 (100.0 -> 90.0); interrupted idle; released E, cancelled move, equipped Xeno-Zapper (hotbar 1)
[combat] fighting: HP 80, swings 6, target position unknown (sweeping)
[combat] END: no damage for 6.1s (hostile dead or disengaged); outcome fought_off; HP lost 20.0, swings 12; holstered (H) -> chisel/empty hand; resuming idle
[combat] ENGAGE: HP dropped 9.9 (80.3 -> 70.4); interrupted idle; released E, cancelled move, equipped Xeno-Zapper (hotbar 1)
[combat] END: no damage for 6.2s (hostile dead or disengaged); outcome fought_off; HP lost 29.9, swings 18; holstered (H) -> chisel/empty hand; resuming idle
[combat] ENGAGE: HP dropped 9.9 (50.8 -> 40.8); interrupted idle; released E, cancelled move, equipped Xeno-Zapper (hotbar 1)
[combat] HP 31 and still taking damage with no healing items; retreating
[combat] END: retreated; outcome retreated; HP lost 20.0, swings 4; holstered (H) -> chisel/empty hand; resuming idle
[tick 55] t=6924.7 pos=(-23426,201321,-5858) move=moving mining=False paused=False health=retreat task=none
[wall] detour: wall/cliff slide stall: got only 156cm closer (attempt 1, left 1500cm) stall at (-23536, 201381, -5973) -> move to (-23048, 199920, -5973)
[combat] ENGAGE: HP dropped 8.1 (23.3 -> 15.2); interrupted travel; released E, cancelled move, equipped Xeno-Zapper (hotbar 1)
[combat] HP critical (15); breaking off and retreating
[combat] END: retreated; outcome retreated; HP lost 18.1, swings 2; holstered (H) -> chisel/empty hand; resuming travel
[combat] ENGAGE: HP dropped 10.0 (16.4 -> 6.4); interrupted idle; released E, cancelled move, equipped Xeno-Zapper (hotbar 1)
[combat] HP critical (6); breaking off and retreating
[combat] END: retreated; outcome retreated; HP lost 16.4, swings 2; holstered (H) -> chisel/empty hand; resuming idle
[tick 95] t=6985.6 pos=(-21566,203208,-6202) move=stuck mining=False paused=False health=retreat task=none
"""


def _live():
    encs = cs.parse_live_log(LIVE_LOG_EXCERPT)
    return encs, cs.summarize_live_encounters(encs)


def test_live_log_encounter_parsing():
    encs, summary = _live()
    assert len(encs) == 5
    assert encs[0].hp_before == 100.0 and encs[0].hp_after_hit == 90.0
    assert encs[0].outcome == "fought_off" and encs[0].swings == 12
    assert encs[0].start_pos == (-34982.0, 203308.0, -3258.0)
    assert encs[2].retreated and encs[2].retreat_hp == 31.0
    assert encs[2].wall_events >= 1  # wall detour logged between encounters 3 and 4
    assert encs[4].stuck_after and encs[4].end_pos == (-21566.0, 203208.0, -6202.0)
    assert summary["stuck_after_retreat"] is True
    assert summary["median_hit_damage"] == pytest.approx(9.9)
    assert summary["lowest_hp"] == pytest.approx(6.4)


def test_live_replay_scenarios_cover_open_multi_chase_and_wall_trap():
    encs, summary = _live()
    scs = {s.name: s for s in cs.live_replay_scenarios(encs, summary)}
    assert {"live_first_fight", "live_two_attackers", "live_chase_during_retreat",
            "live_wall_trap_retreat", "live_full_gauntlet"} <= set(scs)
    assert all(s.live_replay and not s.expose_creatures for s in scs.values())
    assert len(scs["live_two_attackers"].spawns) == 2
    assert scs["live_chase_during_retreat"].spawns[0].persistent
    assert scs["live_wall_trap_retreat"].walls
    assert scs["live_wall_trap_retreat"].pioneer_hp == pytest.approx(50.8)  # retreat encounter that logged the wall detour
    assert scs["live_first_fight"].spawns[0].creature == "fluffy_tailed_hog"  # ~10 dmg hits


def test_creature_config_uses_verified_numbers():
    assert cs.ZAPPER.damage == 5.0 and cs.ZAPPER.reach_cm == 400.0
    assert cs.ZAPPER.second_swing_min_delay_s <= cs.ZAPPER.swing_interval_s <= cs.ZAPPER.second_swing_max_delay_s
    assert cs.CREATURES["fluffy_tailed_hog"].hp == 20.0 and cs.CREATURES["fluffy_tailed_hog"].damage == 10.0
    assert cs.CREATURES["alpha_hog"].hp == 60.0
    assert cs.CREATURES["fluffy_tailed_hog"].charge_speed_cm_s == 2000.0
    assert cs.PIONEER.regen_delay_s == 5.0 and cs.PIONEER.regen_fast_cap == 30.0
    assert cs.AGGRO.fight_threshold == 75.0 and cs.AGGRO.instant_see_cm == 500.0


def test_regen_only_after_five_seconds_and_caps_fast_regen_at_30():
    w = cs.CombatWorld(cs.Scenario("regen", [], pioneer_hp=10.0))
    w.last_damage_t = 0.0
    w.t = 4.0
    w._regen(1.0)
    assert w.hp == 10.0
    w.t = 6.0
    for _ in range(320):  # 16 s of fast regen: 10 + 20 = 30
        w.t += 0.05
        w._regen(0.05)
    assert w.hp == pytest.approx(30.0, abs=0.1)
    for _ in range(200):  # then slow regen above 30
        w.t += 0.05
        w._regen(0.05)
    assert 30.0 < w.hp < 31.5


def test_headless_episode_drives_real_defender_deterministically():
    sc = cs.Scenario("hog", [cs.Spawn("fluffy_tailed_hog", 1500, 300)])
    a = cs.run_episode(sc, BASELINE_TACTIC, seed=1)
    b = cs.run_episode(sc, BASELINE_TACTIC, seed=1)
    assert a == b
    assert a.survived
    world = cs.CombatWorld(sc, seed=1)
    client = cs.SandboxClient(world)
    d = DefenderAgent(client=client, memory=SharedMemory(), tactic=BASELINE_TACTIC)  # type: ignore[arg-type]
    for _ in range(40):
        world.step(cs.DT)
    for _ in range(6):
        d.combat_tick(world.state())
        for _ in range(30):
            world.step(cs.DT)
        if world.equipped:
            break
    assert world.equipped  # Defender equipped the zapper through the shim (equip_hand hook, never hotbar 1)
    assert not any(k in {str(d) for d in range(10)} for k, _ in client.keys)  # no Build Gun hotbar keys
    assert ("LeftMouseButton", "tap") in client.keys


def test_wall_blocks_movement_and_line_of_sight():
    w = cs.CombatWorld(cs.Scenario("wall", [], walls=[cs.Wall(-500, -1000, -500, 1000)]))
    assert not w.los(-1000, 0, 0, 0)
    assert w.los(100, 0, 1000, 0)
    moved = w._move_pioneer(-1000, 0)
    assert moved < 1000 and not w.blocked(w.px, w.py)


def _fake(name, survival, win, scenarios):
    return {"tactic": name, "survival_rate": survival, "win_rate": win,
            "scenarios": {k: {"survival_rate": v} for k, v in scenarios.items()}}


def test_promotion_gate_accepts_strictly_better_tactic():
    base = _fake("baseline", 0.5, 0.45, {"live_a": 0.25, "hog": 1.0})
    cand = _fake("better", 0.95, 0.87, {"live_a": 1.0, "hog": 1.0})
    ok, reasons = cs.promotion_gate(base, cand, ["live_a"])
    assert ok, reasons


def test_promotion_gate_rejects_worse_unsafe_or_live_regressing_tactic():
    base = _fake("baseline", 0.5, 0.45, {"live_a": 0.5, "hog": 1.0})
    worse = _fake("worse", 0.45, 0.40, {"live_a": 0.5, "hog": 1.0})
    assert not cs.promotion_gate(base, worse, ["live_a"])[0]
    unsafe = _fake("unsafe", 0.70, 0.60, {"live_a": 0.7, "hog": 1.0})
    ok, reasons = cs.promotion_gate(base, unsafe, ["live_a"])
    assert not ok and any("safety target" in r for r in reasons)
    regress = _fake("regress", 0.90, 0.80, {"live_a": 0.25, "hog": 1.0})
    ok, reasons = cs.promotion_gate(base, regress, ["live_a"])
    assert not ok and any("live replay" in r for r in reasons)
    tie = _fake("tie", 0.5, 0.45, {"live_a": 0.5, "hog": 1.0})
    assert not cs.promotion_gate(base, tie, ["live_a"])[0]


def test_tournament_ranks_and_promotes_only_through_gate(tmp_path):
    encs, summary = _live()
    scenarios = [s for s in cs.roster_scenarios() if s.name in ("hog_open_field", "alpha_hog")] + \
        [s for s in cs.live_replay_scenarios(encs, summary) if s.name == "live_chase_during_retreat"]
    report = cs.run_tournament(scenarios, episodes=3)
    surv = [c["survival_rate"] for c in report["candidates"]]
    assert surv == sorted(surv, reverse=True)
    assert report["baseline"]["tactic"] == "baseline"
    if report["promoted"]:
        win = next(c for c in report["candidates"] if c["tactic"] == report["promoted"])
        assert win["survival_rate"] > report["baseline"]["survival_rate"]
        assert win["survival_rate"] >= 0.75
        passed = {d["tactic"] for d in report["decisions"] if d["passes_gate"]}
        assert report["promoted"] in passed
    assert not (tmp_path / "learned_profile.json").exists()


def test_promote_writes_profile_and_defender_loads_it(tmp_path):
    profile = tmp_path / "learned_profile.json"
    profile.write_text(json.dumps({"runs": 3, "depleted_deposits": {}}), encoding="utf-8")
    tactic = BASELINE_TACTIC.with_changes("survivor_angled_retreat", retreat_hp=50.0, critical_hp=35.0,
                                          retreat_fight_back=True, retreat_wall_avoid=True,
                                          retreat_heading_offset_deg=60.0, strafe_hold_ms=500)
    report = {"promoted": tactic.name, "promoted_params": tactic.params(), "at": "now",
              "baseline": {"survival_rate": 0.5},
              "candidates": [{"tactic": tactic.name, "survival_rate": 0.95, "win_rate": 0.9}]}
    assert cs.promote_to_profile(report, profile)
    data = json.loads(profile.read_text(encoding="utf-8"))
    assert data["runs"] == 3  # existing keys preserved
    assert data["combat_tactic"]["name"] == "survivor_angled_retreat"

    loaded, note = load_promoted_tactic(profile)
    assert loaded.retreat_hp == 50.0 and loaded.retreat_fight_back
    d = DefenderAgent(client=cs.SandboxClient(cs.CombatWorld(cs.Scenario("x", []))),  # type: ignore[arg-type]
                      memory=SharedMemory(), tactic_profile_path=str(profile))
    assert d.tactic is not None and d.tactic.name == "survivor_angled_retreat"
    d.combat_tick({"pioneer": {"present": True, "health": 100.0}, "game_time_seconds": 1.0})
    assert d.combat is not None and d.combat.retreat_hp == 50.0 and d.combat.critical_hp == 35.0

    # self-improvement checkpoints must not drop the promoted tactic
    imp = SelfImprover(state_dir=tmp_path)
    imp.checkpoint("test")
    assert json.loads(profile.read_text(encoding="utf-8"))["combat_tactic"]["name"] == "survivor_angled_retreat"


def test_defender_defaults_to_baseline_tactic_without_promotion(tmp_path):
    d = DefenderAgent(client=cs.SandboxClient(cs.CombatWorld(cs.Scenario("x", []))),  # type: ignore[arg-type]
                      memory=SharedMemory(), tactic_profile_path=str(tmp_path / "missing.json"))
    assert d.tactic == BASELINE_TACTIC
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"combat_tactic": {"name": "bad", "params": {"retreat_hp": "lots",
                                                                          "strafe_mode": "sideways",
                                                                          "critical_hp": 999}}}), encoding="utf-8")
    t, _ = load_promoted_tactic(bad)
    assert t.retreat_hp == BASELINE_TACTIC.retreat_hp
    assert t.strafe_mode == "alternate"
    assert t.critical_hp == 80.0  # clamped
    assert tactic_from_params(None).params() == BASELINE_TACTIC.params()


def test_cli_runs_and_saves_history(tmp_path, capsys):
    log = tmp_path / "live.log"
    log.write_text(LIVE_LOG_EXCERPT, encoding="utf-8")
    rc = cs.main(["--log", str(log), "--episodes", "1", "--profile", str(tmp_path / "learned_profile.json"),
                  "--save-scenarios", str(tmp_path / "scenarios.json")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Promotion gate" in out and "baseline" in out
    hist = json.loads((tmp_path / "combat_sandbox_history.json").read_text(encoding="utf-8"))
    assert len(hist["runs"]) == 1 and hist["runs"][0]["live_summary"]["encounters"] == 5
    assert not (tmp_path / "learned_profile.json").exists()  # no --promote: nothing promoted to disk
    assert (tmp_path / "scenarios.json").exists()


def test_parallel_workers_match_sequential_results():
    encs, summary = _live()
    scenarios = cs.roster_scenarios()[:3] + cs.sweep_scenarios()
    seq = cs.run_tournament(scenarios, episodes=2, workers=1)
    par = cs.run_tournament(scenarios, episodes=2, workers=2)
    assert par["workers"] == 2
    for key in ("survival_rate", "win_rate", "avg_hp_left", "scenarios", "by_enemy"):
        assert par["baseline"][key] == seq["baseline"][key]
    assert [c["tactic"] for c in par["candidates"]] == [c["tactic"] for c in seq["candidates"]]
    assert par["promoted"] == seq["promoted"]


def test_sweep_covers_each_enemy_and_distance_and_breakdown_is_saved(tmp_path):
    sweep = cs.sweep_scenarios()
    assert len(sweep) == len(cs.SWEEP_ENEMIES) * 3
    assert {s.distance_band for s in sweep} == {"close", "medium", "long"}
    assert {s.enemy_type for s in sweep} == set(cs.SWEEP_ENEMIES.values())
    report = cs.run_tournament(cs.roster_scenarios() + sweep, episodes=1, workers=1)
    base = report["baseline"]
    assert "Crab Hatcher" in base["by_enemy"] and "Alpha Hog" in base["by_enemy"]
    assert set(base["by_distance"]) == {"close", "medium", "long"}
    assert "baseline" in report["enemy_breakdown"]
    text = cs.format_report(report)
    assert "Per-enemy survival / win" in text and "Starting-distance sweep" in text
    cs.save_history(report, tmp_path / "h.json")
    saved = json.loads((tmp_path / "h.json").read_text(encoding="utf-8"))["runs"][-1]
    assert saved["enemy_breakdown"]["baseline"]


def test_custom_roster_json_maps_discovered_classes(tmp_path):
    roster = tmp_path / "creature_roster.json"
    roster.write_text(json.dumps({"classes": [{"class_name": "Char_Hog_C"}, {"class_name": "Char_AlphaHog_C"},
                                              {"class_name": "Char_Spitter_C"}, {"class_name": "Char_SpaceRabbit_C"},
                                              {"class_name": "Char_NuclearHog_C",
                                               "stats": {"hp": 200.0, "damage": 40.0}}]}), encoding="utf-8")
    mapped, unmapped = cs.load_roster_json(roster)
    assert {"fluffy_tailed_hog", "alpha_hog", "plasma_spitter_forest"} <= set(mapped)
    assert unmapped == ["Char_SpaceRabbit_C"]
    custom = [k for k in mapped if k.startswith("custom_")]
    assert custom and cs.CREATURES[custom[0]].hp == 200.0
    assert cs.resolve_workers("1") == 1 and cs.resolve_workers("3") == 3 and cs.resolve_workers("auto") >= 1
