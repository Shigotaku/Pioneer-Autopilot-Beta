"""Run scoring from /api/state telemetry, the JSONL leaderboard, and the planner hook."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent import main as agent_main
from agent import run_scorer as run_scorer_mod
from agent.planner import Planner
from agent.run_scorer import (DROP_POD_BONUS, KILL_BONUS, RESOURCE_PER_ITEM, STRUCTURE_BONUS,
                              SURVIVAL_PER_S, RunScorer, format_leaderboard, parse_rating, top_runs)
from agent.run_scorer import WALL_BUMP_PENALTY


def st(t, inv=None, dead=False, buildings=None, hub=False, creatures=None, health=100):
    return {"ok": True, "game_time_seconds": t,
            "pioneer": {"is_dead": dead, "health": health, "inventory": inv or []},
            "buildings": buildings or [], "has_hub": hub, "nearby_creatures": creatures or []}


def lines(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def test_scoring_math_survival_dominates_and_wall_bumps_cost_five(tmp_path):
    assert WALL_BUMP_PENALTY == -5
    s = RunScorer("a", tmp_path / "lb.jsonl")
    s.observe(st(0), wall_bumps=0)
    s.observe(st(100), wall_bumps=3)
    assert s.survival_s == 100.0
    assert s.score == 100 * SURVIVAL_PER_S - 3 * 5
    assert SURVIVAL_PER_S * 100 > RESOURCE_PER_ITEM * 100 and DROP_POD_BONUS > KILL_BONUS


def test_survival_ignores_decreases_and_dead_time(tmp_path):
    s = RunScorer("a", tmp_path / "lb.jsonl")
    s.observe(st(10.0))
    s.observe(st(25.0))                  # +15
    s.observe(st(22.0))                  # -3 is within the reload tolerance: no credit, no end
    s.observe(st(30.0))                  # +8 from the 22 baseline
    assert s.survival_s == 23.0
    assert s.score == SURVIVAL_PER_S * 23.0


def test_resources_baseline_gains_and_no_credit_for_decreases(tmp_path):
    s = RunScorer("a", tmp_path / "lb.jsonl")
    s.observe(st(0, inv=[{"item": "Iron Ore", "amount": 50}]))   # baseline, not counted
    assert s.resources_gathered == 0
    s.observe(st(1, inv=[{"item": "Iron Ore", "amount": 60}, {"item": "Stone", "amount": 5}]))
    assert s.resources_gathered == 15                            # +10 iron, +5 stone
    s.observe(st(2, inv=[{"item": "Iron Ore", "amount": 20}, {"item": "Stone", "amount": 5}]))
    assert s.resources_gathered == 15                            # spending is not a loss
    assert s.score == SURVIVAL_PER_S * 2 + RESOURCE_PER_ITEM * 15


def test_inventory_as_dict_and_single_stack(tmp_path):
    s = RunScorer("a", tmp_path / "lb.jsonl")
    s.observe(st(0, inv={"Iron Ore": 1}))
    s.observe(st(1, inv={"Iron Ore": 4}))
    assert s.resources_gathered == 3
    s.observe({"ok": True, "game_time_seconds": 2,
               "pioneer": {"health": 100, "inventory": {"item": "Stone", "amount": 2}}})
    s.observe({"ok": True, "game_time_seconds": 3,
               "pioneer": {"health": 100, "inventory": {"item": "Stone", "amount": 6}}})
    assert s.resources_gathered == 3 + 2 + 4


def test_drop_pod_latches_on_flag_hub_or_hub_parts(tmp_path):
    s = RunScorer("a", tmp_path / "lb.jsonl")
    s.observe(st(0))
    assert s.score == 0
    s.observe(st(1), drop_pod_done=True)
    assert s.drop_pod_dismantled and s.score == DROP_POD_BONUS + SURVIVAL_PER_S * 1
    s.observe(st(2), drop_pod_done=False)
    assert s.drop_pod_dismantled                                 # latched
    h = RunScorer("b", tmp_path / "lb.jsonl")
    h.observe(st(0, hub=True))
    assert h.drop_pod_dismantled
    p = RunScorer("c", tmp_path / "lb.jsonl")
    p.observe(st(0, inv=[{"item": "HUB Parts", "amount": 1}]))
    assert p.drop_pod_dismantled


def test_kills_dedupe_and_ignore_creatures_dead_at_first_sight(tmp_path):
    s = RunScorer("a", tmp_path / "lb.jsonl")
    s.observe(st(0, creatures=[{"id": 7, "is_dead": True}, {"id": 8, "is_dead": False}]))
    assert s.kills == 0                                          # 7 was already dead: not ours
    s.observe(st(1, creatures=[{"id": 8, "alive": False}]))      # 8 seen alive, now dead
    s.observe(st(2, creatures=[{"id": 8, "alive": False}]))      # dedupe
    assert s.kills == 1
    assert s.score == KILL_BONUS + SURVIVAL_PER_S * 2


def test_structures_is_max_and_at_least_one_with_hub(tmp_path):
    s = RunScorer("a", tmp_path / "lb.jsonl")
    s.observe(st(0, buildings=[{"id": "b1"}, {"id": "hub"}], hub=True))
    s.observe(st(1, buildings=[{"id": "b1"}]))
    assert s.structures == 2
    h = RunScorer("b", tmp_path / "lb.jsonl")
    h.observe(st(0, hub=True))
    assert h.structures == 1


def test_observe_ignores_states_without_pioneer(tmp_path):
    s = RunScorer("a", tmp_path / "lb.jsonl")
    assert s.observe({"ok": False, "error": "no game"}) is None
    assert s.observe({"game_time_seconds": 5}) is None
    assert s.finish("x") is None
    assert not (tmp_path / "lb.jsonl").exists()


def test_death_ends_run_appends_record_and_resets(tmp_path):
    path = tmp_path / "run_leaderboard.jsonl"
    s = RunScorer("slot", path)
    s.observe(st(0, buildings=[{"id": "hub"}], hub=True))
    s.observe(st(40, inv=[{"item": "Iron Ore", "amount": 5}]))
    s.observe(st(41, inv=[{"item": "Iron Ore", "amount": 9}]))
    assert s.observe(st(50, dead=True)) == "death"
    rec, = lines(path)
    assert rec["end_reason"] == "death" and rec["save_name"] == "slot"
    assert rec["survival_s"] == 41.0 and rec["resources_gathered"] == 9   # 0->5 iron, 5->9 iron
    assert rec["structures_built"] == 1 and rec["drop_pod_dismantled"] is True
    assert rec["total_score"] == round(41 + 0.5 * 9 + DROP_POD_BONUS + STRUCTURE_BONUS, 1)
    assert set(rec["breakdown"]) == {"survival", "resources", "drop_pod", "kills", "structures",
                                     "wall_bumps", "manual_rating"}
    assert rec["run_id"].endswith("-slot") and len(rec["run_id"].split("-")[0]) == 8
    assert s.survival_s == 0 and s.score == 0                    # reset for the next run
    assert s.observe(st(60, dead=True)) is None                  # still dead: not a new run
    assert s.observe(st(0)) is None                              # respawn/reload baseline
    assert s.observe(st(3)) is None
    assert s.survival_s == 3.0


def test_backward_game_time_ends_run_as_reload(tmp_path):
    path = tmp_path / "lb.jsonl"
    s = RunScorer("slot", path)
    s.observe(st(100.0))
    s.observe(st(120.0))
    assert s.observe(st(2.0)) == "reload"
    rec, = lines(path)
    assert rec["end_reason"] == "reload" and rec["survival_s"] == 20.0
    assert s.survival_s == 0
    s.observe(st(2.0))
    s.observe(st(4.0))
    assert s.survival_s == 2.0


def test_wall_bumps_from_planner_counter_are_per_run(tmp_path):
    path = tmp_path / "lb.jsonl"
    s = RunScorer("slot", path)
    s.observe(st(0), wall_bumps=4)
    s.observe(st(1), wall_bumps=5)
    assert s.wall_bumps == 5
    s.finish("shutdown")
    s.observe(st(0), wall_bumps=5)                               # counter carried over, no new bumps
    s.observe(st(1), wall_bumps=6)
    assert s.wall_bumps == 1
    assert lines(path)[0]["wall_bumps"] == 5


def test_finish_is_idempotent_and_skips_empty_runs(tmp_path):
    path = tmp_path / "lb.jsonl"
    s = RunScorer("slot", path)
    assert s.finish("shutdown") is None and not path.exists()
    s.observe(st(0)); s.observe(st(10))
    rec = s.finish("shutdown")
    assert rec["end_reason"] == "shutdown"
    assert s.finish("exit") is None
    assert len(lines(path)) == 1


def test_top_runs_sorted_limited_and_tolerant(tmp_path):
    path = tmp_path / "lb.jsonl"
    assert top_runs(path) == []                                  # missing file
    recs = [{"run_id": "a", "total_score": 10}, {"run_id": "b", "total_score": 30},
            {"run_id": "c", "total_score": 20}]
    path.write_text("\n".join(json.dumps(r) for r in recs) + "\n\nnot json\n[1]\n", encoding="utf-8")
    assert [r["run_id"] for r in top_runs(path)] == ["b", "c", "a"]
    assert [r["run_id"] for r in top_runs(path, limit=2)] == ["b", "c"]


def test_format_leaderboard_ranks_rows(tmp_path):
    assert format_leaderboard([]) == "no runs recorded yet"
    runs = [{"run_id": "20260101-000000-s1", "save_name": "s1", "total_score": 99.5,
             "survival_s": 60, "resources_gathered": 7, "drop_pod_dismantled": True,
             "kills": 2, "structures_built": 3, "wall_bumps": 1}]
    out = format_leaderboard(runs).splitlines()
    assert out[0].split()[:3] == ["rank", "total", "run_id"]
    assert out[1].split()[:4] == ["1", "99.5", "20260101-000000-s1", "s1"]


def test_planner_hook_scores_steps_and_finalize(tmp_path, monkeypatch):
    monkeypatch.setenv("PIONEER_AGENT_STATE_DIR", str(tmp_path))
    states = iter([st(0), st(10, health=0)])
    monkeypatch.setattr(agent_main, "_orig_step", lambda self: next(states))
    monkeypatch.setattr(agent_main, "_orig_finalize", lambda self, reason: None)
    fake = SimpleNamespace(client=SimpleNamespace(base_url="http://127.0.0.1:8090"),
                           wall_router=SimpleNamespace(wall_bump_penalties=2), drop_pod_done=False)
    assert Planner.step(fake)["game_time_seconds"] == 0
    assert fake._run_scorer.save_name == "8090"
    Planner.step(fake)                                           # health 0 -> death ends the run
    rec, = lines(tmp_path / "run_leaderboard.jsonl")
    assert rec["end_reason"] == "death" and rec["save_name"] == "8090"

    monkeypatch.setattr(agent_main, "_orig_step", lambda self: st(0))
    Planner.step(fake)
    Planner.finalize_self_improvement(fake, "exit")              # scorer finishes with the reason
    assert [r["end_reason"] for r in lines(tmp_path / "run_leaderboard.jsonl")] == ["death", "exit"]


def _seen_scorer(tmp_path, name="slot"):
    s = RunScorer(name, tmp_path / "lb.jsonl")
    s.observe(st(0))
    s.observe(st(10))
    return s


def test_rating_4_gives_plus_50_and_clears_warning(tmp_path):
    s = _seen_scorer(tmp_path)
    assert s.rate(1) == "final_warning"
    assert s.rate(4) == "best"
    assert s.final_warning is False
    assert s.manual_rating_points == 0 and s.breakdown()["manual_rating"] == 0   # -50 + 50
    assert not (tmp_path / "lb.jsonl").exists()                  # nothing finished


def test_rating_3_gives_plus_25_and_clears_warning(tmp_path):
    s = _seen_scorer(tmp_path)
    assert s.rate(1) == "final_warning"
    assert s.rate(3) == "good"
    assert s.final_warning is False
    assert s.manual_rating_points == -25                         # -50 + 25


def test_rating_2_is_neutral_zero_and_changes_nothing(tmp_path):
    s = _seen_scorer(tmp_path)
    assert s.rate(2) == "neutral"
    assert s.manual_rating_points == 0 and not s.reset_requested and not s.final_warning
    assert s.survival_s == 10.0                                  # run still going
    assert not (tmp_path / "lb.jsonl").exists()


def test_first_1_gives_minus_50_and_sets_final_warning_without_reset(tmp_path):
    s = _seen_scorer(tmp_path)
    assert s.rate(1) == "final_warning"
    assert s.final_warning and not s.reset_requested
    assert s.manual_rating_points == -50 and s.survival_s == 10.0
    assert not (tmp_path / "lb.jsonl").exists()


def test_second_consecutive_1_resets_logs_and_applies_penalty(tmp_path):
    path = tmp_path / "lb.jsonl"
    s = _seen_scorer(tmp_path)
    s.rate(1)
    assert s.rate(1) == "manual_reset"
    rec, = lines(path)
    assert rec["end_reason"] == "manual_reset" and rec["manual_ratings"] == [1, 1]
    assert rec["final_warning"] is True
    assert rec["breakdown"]["manual_rating"] == -50 - 50 - 100
    assert rec["total_score"] == round(10 * SURVIVAL_PER_S - 200, 1)
    assert s.reset_requested is True
    assert s.survival_s == 0 and s.manual_ratings == [] and not s.final_warning   # fresh counters


def test_1_then_2_neutral_does_not_reset(tmp_path):
    s = _seen_scorer(tmp_path)
    s.rate(1)
    assert s.rate(2) == "neutral"
    assert s.final_warning and not s.reset_requested
    assert s.manual_rating_points == -50
    assert not (tmp_path / "lb.jsonl").exists()


def test_1_then_new_wall_bump_resets_from_observe(tmp_path):
    path = tmp_path / "lb.jsonl"
    s = RunScorer("slot", path)
    s.observe(st(0), wall_bumps=2)
    s.observe(st(1), wall_bumps=2)
    assert s.rate(1) == "final_warning"
    assert s.observe(st(2), wall_bumps=2) is None                # no new bump: still only a warning
    assert s.observe(st(3), wall_bumps=3) == "manual_reset"      # new bump after the warning
    rec, = lines(path)
    assert rec["end_reason"] == "manual_reset" and rec["wall_bumps"] == 3
    assert rec["breakdown"]["manual_rating"] == -50 - 100
    assert s.reset_requested is True and s.wall_bumps == 0


def test_1_then_3_then_1_is_only_a_warning_again(tmp_path):
    path = tmp_path / "lb.jsonl"
    s = _seen_scorer(tmp_path)
    assert s.rate(1) == "final_warning"
    assert s.rate(3) == "good"
    assert s.rate(1) == "final_warning"                          # not a reset: the 3 cleared it
    assert s.final_warning and not s.reset_requested
    assert not path.exists()


def test_invalid_rating_raises(tmp_path):
    s = _seen_scorer(tmp_path)
    for bad in (0, 5, -1):
        with pytest.raises(ValueError):
            s.rate(bad)
    assert s.manual_ratings == []


def test_record_contains_manual_ratings_and_breakdown(tmp_path):
    s = _seen_scorer(tmp_path)
    s.rate(4)
    s.rate(1)
    rec = s.record("shutdown")
    assert rec["manual_ratings"] == [4, 1]
    assert rec["final_warning"] is True
    assert rec["breakdown"]["manual_rating"] == 0.0
    assert rec["total_score"] == round(10 * SURVIVAL_PER_S + 0, 1)


def test_parse_rating_accepts_bare_and_prefixed_forms():
    for text, want in [("1", 1), ("2", 2), ("3", 3), ("4", 4), ("rate 1", 1), ("Rate 2", 2), ("RATE 3", 3),
                       ("  3  ", 3), ("/ai 2", 2), ("/ai 4", 4), ("/ai rate 1", 1), ("/AI Rate 3", 3)]:
        assert parse_rating(text) == want, text
    for text in ["", "5", "0", "12", "rate", "rate 5", "good", "1 2", "rate 1 please", "/ai", None]:
        assert parse_rating(text) is None, text


def test_handle_command_rating_applies_and_resets_without_save_load(tmp_path, monkeypatch):
    monkeypatch.setenv("PIONEER_AGENT_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("PIONEER_RESET_SAVE", raising=False)
    loads, original = [], []
    monkeypatch.setattr(agent_main, "_orig_handle_command", lambda self, text: original.append(text))
    fake = SimpleNamespace(client=SimpleNamespace(base_url="http://127.0.0.1:8090",
                                                  load_save=lambda name: loads.append(name)))
    fake._run_scorer = _seen_scorer(tmp_path, name="8090")
    Planner.handle_command(fake, "1")
    assert fake._run_scorer.final_warning and not loads
    Planner.handle_command(fake, "rate 1")                       # second 1: reset, no save configured
    assert loads == [] and original == []                        # never fell through to the chat handler
    rec, = lines(tmp_path / "lb.jsonl")
    assert rec["end_reason"] == "manual_reset" and rec["save_name"] == "8090"
    assert fake._run_scorer.reset_requested is False             # the reset was acted on here
    Planner.handle_command(fake, "pause")                        # non-rating commands pass through
    assert original == ["pause"]


def test_handle_command_reset_loads_named_save_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("PIONEER_AGENT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("PIONEER_RESET_SAVE", "checkpoint-a")
    loads = []
    monkeypatch.setattr(agent_main, "_orig_handle_command", lambda self, text: None)
    fake = SimpleNamespace(client=SimpleNamespace(base_url="http://127.0.0.1:8090",
                                                  load_save=lambda name: loads.append(name) or {"ok": True}))
    fake._run_scorer = _seen_scorer(tmp_path, name="8090")
    Planner.handle_command(fake, "2")                            # neutral: no reset
    assert loads == []
    Planner.handle_command(fake, "1")                            # warning
    Planner.handle_command(fake, "1")                            # second 1: reset loads the named save
    assert loads == ["checkpoint-a"]


def test_cli_rate_posts_command_to_api(monkeypatch, capsys):
    posted = []

    def fake_post(url, json=None, timeout=None):
        posted.append((url, json))
        return SimpleNamespace(json=lambda: {"ok": True, "command": json["command"]})

    monkeypatch.setattr(run_scorer_mod.httpx, "post", fake_post)
    monkeypatch.setenv("PIONEER_API_URL", "http://127.0.0.1:9999")
    assert run_scorer_mod.main(["--rate", "3"]) == 0
    assert run_scorer_mod.main(["--rate", "2", "--url", "http://10.0.0.5:8090/"]) == 0
    assert posted == [("http://127.0.0.1:9999/api/command", {"command": "rate 3"}),
                      ("http://10.0.0.5:8090/api/command", {"command": "rate 2"})]
    out = capsys.readouterr().out
    assert '"command": "rate 3"' in out and '"command": "rate 2"' in out   # mod's JSON reply is printed


def test_planner_hook_never_breaks_the_step(tmp_path, monkeypatch):
    monkeypatch.setenv("PIONEER_AGENT_STATE_DIR", str(tmp_path))
    bad = st(0, health="abc")                                    # float() fails inside observe
    monkeypatch.setattr(agent_main, "_orig_step", lambda self: bad)
    fake = SimpleNamespace(client=SimpleNamespace(base_url="http://127.0.0.1:8090"),
                           wall_router=SimpleNamespace(wall_bump_penalties=0), drop_pod_done=False)
    assert Planner.step(fake) is bad


def test_command_center_button_reaches_both_agents(tmp_path, monkeypatch):
    from agent import command_center_hud as hud
    from agent.self_improve import SelfImprover
    agents = [tmp_path / "a1", tmp_path / "a2"]
    for a in agents:
        (a / "agent_state").mkdir(parents=True)
    monkeypatch.setattr(hud, "A1", agents[0])
    monkeypatch.setattr(hud, "A2", agents[1])
    monkeypatch.setattr(hud, "agent_procs", lambda: [{"CommandLine": "agent.main --url http://127.0.0.1:8090"}])
    readers = [SelfImprover(state_dir=a / "agent_state") for a in agents]
    said = []
    hud.Hud.rate(SimpleNamespace(say=said.append), 4)
    assert [r.read_new_ratings() for r in readers] == [[4], [4]]   # 4 reaches both agents' readers
    assert "Best" in said[0] and "Agent 2" in said[0] and "Agent 1" not in said[0]


def test_rating_scores_and_reaches_the_planner(tmp_path, monkeypatch):
    applied = []
    fake = SimpleNamespace(client=SimpleNamespace(base_url="http://127.0.0.1:8090"), _apply_rating=applied.append)
    fake._run_scorer = _seen_scorer(tmp_path)
    Planner.handle_command(fake, "rate 4")
    assert applied == [4] and fake._run_scorer.manual_rating_points == 50.0
