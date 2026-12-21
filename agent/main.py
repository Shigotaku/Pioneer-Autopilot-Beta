"""Entrypoint for the Pioneer Autopilot autonomous agent."""

from __future__ import annotations

import functools
import os
import sys
from urllib.parse import urlsplit

import json

from agent.planner import Planner, main
from agent.self_improve import SelfImprover
from agent.run_scorer import RunScorer, parse_rating

def _read_new_ratings(self) -> list[int]:
    """Ratings the Command Center appended to this agent's run_lessons.jsonl since the last call."""
    if not hasattr(self, "_ratings_pos"):  # start at the end: ignore ratings from before this launch
        self._ratings_pos = self.lessons_path.stat().st_size if self.lessons_path.exists() else 0
    try:
        if not self.lessons_path.exists() or self.lessons_path.stat().st_size <= self._ratings_pos:
            return []
        with open(self.lessons_path, "rb") as fh:
            fh.seek(self._ratings_pos)
            data = fh.read()
    except OSError:
        return []
    data = data[:data.rfind(b"\n") + 1]
    self._ratings_pos += len(data)
    found = []
    for line in data.splitlines():
        try:
            rating = json.loads(line).get("sora_rating")
        except (ValueError, AttributeError):
            continue
        if rating in (1, 2, 3, 4):
            found.append(rating)
    return found


if not hasattr(SelfImprover, "read_new_ratings"):
    SelfImprover.read_new_ratings = _read_new_ratings
    _orig_improver_init = SelfImprover.__init__

    def _improver_init(self, *a, **kw):
        _orig_improver_init(self, *a, **kw)
        self._ratings_pos = self.lessons_path.stat().st_size if self.lessons_path.exists() else 0

    SelfImprover.__init__ = _improver_init

_orig_step = Planner.step
_orig_finalize = Planner.finalize_self_improvement
_orig_handle_command = Planner.handle_command


def _scorer(planner) -> RunScorer:
    if getattr(planner, "_run_scorer", None) is None:
        url = planner.client.base_url
        planner._run_scorer = RunScorer(save_name=str(urlsplit(url).port or url))
    return planner._run_scorer


def _reset_game(planner) -> None:
    save = os.environ.get("PIONEER_RESET_SAVE")
    try:
        if save:
            print(f"[score] manual reset: load_save({save!r}) -> {planner.client.load_save(save)}", flush=True)
        else:  # never default to "zero": that checkpoint must not be touched
            print("[score] manual reset: run logged; set PIONEER_RESET_SAVE=<save name> to reload a save", flush=True)
    except Exception as exc:
        print(f"[score] manual reset skipped: {exc}", file=sys.stderr, flush=True)


@functools.wraps(_orig_step)
def _step(self):
    state = _orig_step(self)
    try:  # Command Center rating buttons (run_lessons.jsonl); /ai ratings arrive via handle_command
        improver = getattr(self, "self_improver", None)
        for rating in improver.read_new_ratings() if improver is not None else []:
            Planner.handle_command(self, f"rate {rating}")
    except Exception as exc:
        print(f"[score] button rating skipped: {exc}", file=sys.stderr, flush=True)
    try:
        if isinstance(state, dict) and "pioneer" in state:
            scorer = _scorer(self)
            reason = scorer.observe(state, wall_bumps=getattr(self.wall_router, "wall_bump_penalties", 0),
                                    drop_pod_done=getattr(self, "drop_pod_done", False))
            if reason:
                print(f"[score] run ended: {reason}", flush=True)
            if scorer.reset_requested:  # e.g. a wall bump after a final warning
                scorer.reset_requested = False
                _reset_game(self)
    except Exception as exc:  # scoring must never break the agent loop
        print(f"[score] skipped: {exc}", file=sys.stderr, flush=True)
    return state


@functools.wraps(_orig_handle_command)
def _handle_command(self, text: str) -> None:
    rating = parse_rating(text)
    if rating is None:
        return _orig_handle_command(self, text)
    try:
        scorer = _scorer(self)
        result = scorer.rate(rating)
        print(f"[score] rating {rating} -> {result}", flush=True)
        if result == "manual_reset":
            scorer.reset_requested = False
            _reset_game(self)
    except Exception as exc:
        print(f"[score] rating skipped: {exc}", file=sys.stderr, flush=True)
    try:
        self._apply_rating(rating)  # change what the planner does, not only the score
    except Exception as exc:
        print(f"[rating] not applied: {exc!r}", file=sys.stderr, flush=True)


@functools.wraps(_orig_finalize)
def _finalize(self, reason: str = "shutdown"):
    try:
        return _orig_finalize(self, reason)
    finally:
        try:
            if getattr(self, "_run_scorer", None) is not None:
                self._run_scorer.finish(reason)
        except Exception as exc:
            print(f"[score] finish skipped: {exc}", file=sys.stderr, flush=True)


Planner.step = _step
Planner.finalize_self_improvement = _finalize
Planner.handle_command = _handle_command

if __name__ == "__main__":
    raise SystemExit(main())
