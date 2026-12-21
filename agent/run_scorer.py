"""Per-run score from /api/state telemetry, plus a JSONL leaderboard of finished runs.

Run: python -m agent.run_scorer [--limit N] [--path P] [--rate {1,2,3,4} [--url URL]]
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

from agent.creature_roster import creatures_from_state
import re

from agent.self_improve import default_state_dir

# Kept here so the scorer works on the 83d3a85 rollback (those modules lack these helpers).
WALL_BUMP_PENALTY = -5
_RATING_RE = re.compile(r"^\s*(?:/ai\s*)?(?:rate\s+)?([1234])\s*$", re.IGNORECASE)


def parse_rating(text: str) -> int | None:
    m = _RATING_RE.match(text or "")
    return int(m.group(1)) if m else None

SURVIVAL_PER_S = 1.0        # highest: staying alive dominates a normal run
RESOURCE_PER_ITEM = 0.5     # second tier
DROP_POD_BONUS = 150.0      # second tier milestone: Starting Drop Pod dismantled
KILL_BONUS = 25.0           # bonus per enemy defeated
STRUCTURE_BONUS = 20.0      # bonus per building placed (including the HUB)
GAME_TIME_RESET_S = 5.0     # game time jumping back by more than this means reload / new game
RATING_BEST = 50.0          # manual rating 4: best / great job (also clears a final warning)
RATING_GOOD = 25.0          # manual rating 3: good (also clears a final warning)
RATING_NEUTRAL = 0.0        # manual rating 2: neutral / meh
RATING_BAD = -50.0          # manual rating 1: final warning / bad job (second 1 or new wall bump resets)
RESET_PENALTY = -100.0      # applied when a manual reset ends the run


def default_leaderboard_path() -> Path:
    return default_state_dir() / "run_leaderboard.jsonl"


def _inventory_counts(state: dict[str, Any]) -> dict[str, int]:
    inv = (state.get("pioneer") or {}).get("inventory") or []
    if isinstance(inv, dict) and "item" in inv:
        inv = [inv]
    if isinstance(inv, dict):
        return {str(k): int(v) for k, v in inv.items()}
    counts: dict[str, int] = {}
    for stack in inv:
        if isinstance(stack, dict) and stack.get("item"):
            counts[stack["item"]] = counts.get(stack["item"], 0) + int(stack.get("amount", 0))
    return counts


class RunScorer:
    def __init__(self, save_name: str = "", path: Path | None = None):
        self.save_name = save_name
        self.path = path or default_leaderboard_path()
        self._bump_raw = 0    # last cumulative wall-bump counter the planner passed in
        self._bump_base = 0   # counter value at the start of the current run
        self.reset_requested = False  # set by a manual reset; the caller clears it after acting
        self._reset()

    def _reset(self) -> None:
        self.survival_s = 0.0
        self.resources_gathered = 0
        self.kills = 0
        self.structures = 0
        self.wall_bumps = 0
        self.drop_pod_dismantled = False
        self.manual_ratings: list[int] = []
        self.manual_rating_points = 0.0
        self.final_warning = False
        self._warn_bumps = 0  # wall_bumps when the final warning was set
        self._last_time: float | None = None
        self._last_inv: dict[str, int] | None = None
        self._alive_ids: set[Any] = set()
        self._killed_ids: set[Any] = set()
        self._seen = False    # True once an alive state of this run was observed
        self._started = ""

    def breakdown(self) -> dict[str, float]:
        return {
            "survival": SURVIVAL_PER_S * self.survival_s,
            "resources": RESOURCE_PER_ITEM * self.resources_gathered,
            "drop_pod": DROP_POD_BONUS if self.drop_pod_dismantled else 0.0,
            "kills": KILL_BONUS * self.kills,
            "structures": STRUCTURE_BONUS * self.structures,
            "wall_bumps": WALL_BUMP_PENALTY * self.wall_bumps,
            "manual_rating": self.manual_rating_points,
        }

    def rate(self, rating: int) -> str:
        """Apply Sora's manual rating, 1-4 higher = better: 4 best +50, 3 good +25, 2 neutral 0,
        1 final warning / bad job -50 (second 1 or new wall bump resets)."""
        if rating not in (1, 2, 3, 4):
            raise ValueError(f"rating must be 1, 2, 3 or 4, got {rating!r}")
        self.manual_ratings.append(rating)
        if rating in (3, 4):
            self.final_warning = False
            self.manual_rating_points += RATING_BEST if rating == 4 else RATING_GOOD
            return "best" if rating == 4 else "good"
        if rating == 2:
            self.manual_rating_points += RATING_NEUTRAL
            return "neutral"
        self.manual_rating_points += RATING_BAD
        if self.final_warning:
            return self._manual_reset()
        self.final_warning = True
        self._warn_bumps = self.wall_bumps
        return "final_warning"

    def _manual_reset(self) -> str:
        self.manual_rating_points += RESET_PENALTY
        if self.finish("manual_reset") is None:  # run never seen: nothing to log, still clear the counters
            self._reset()
        self.reset_requested = True
        return "manual_reset"

    @property
    def score(self) -> float:
        return sum(self.breakdown().values())

    def observe(self, state: dict[str, Any], wall_bumps: int = 0, drop_pod_done: bool = False) -> str | None:
        """Feed one /api/state snapshot. Returns the end reason if this snapshot closed a run."""
        if not isinstance(state, dict) or not state.get("ok", True) or "pioneer" not in state:
            return None
        pioneer = state.get("pioneer") or {}
        health = pioneer.get("health")
        dead = bool(pioneer.get("is_dead")) or (health is not None and float(health) <= 0)
        now = float(state.get("game_time_seconds") or 0.0)

        reason = None
        if dead and self._seen:
            reason = "death"
        elif self._last_time is not None and now < self._last_time - GAME_TIME_RESET_S:
            reason = "reload"
        if reason:
            self.finish(reason)
            return reason
        if dead:
            return None  # not in a run yet (e.g. still dead after a finished run)

        if not self._seen:
            self._started = time.strftime("%Y%m%d-%H%M%S")
            self._seen = True
        if self._last_time is not None and now > self._last_time:
            self.survival_s += now - self._last_time
        self._last_time = now

        inv = _inventory_counts(state)
        if self._last_inv is not None:
            for item, amount in inv.items():
                self.resources_gathered += max(0, amount - self._last_inv.get(item, 0))
        self._last_inv = inv
        self.drop_pod_dismantled |= bool(drop_pod_done or state.get("has_hub") or "HUB Parts" in inv)

        for creature in creatures_from_state(state):
            cid = creature.get("id")
            if cid is None:
                continue
            if creature.get("is_dead") is True or creature.get("alive") is False:
                if cid in self._alive_ids and cid not in self._killed_ids:
                    self._killed_ids.add(cid)
                    self.kills += 1
            else:
                self._alive_ids.add(cid)

        built = len(state.get("buildings") or [])
        self.structures = max(self.structures, max(built, 1) if state.get("has_hub") else built)
        self._bump_raw = wall_bumps
        self.wall_bumps = max(self.wall_bumps, wall_bumps - self._bump_base)
        if self.final_warning and self.wall_bumps > self._warn_bumps:
            return self._manual_reset()
        return None

    def record(self, reason: str = "") -> dict[str, Any]:
        breakdown = {k: round(v, 1) for k, v in self.breakdown().items()}
        return {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "run_id": f"{self._started}-{self.save_name}",
            "save_name": self.save_name,
            "end_reason": reason,
            "survival_s": round(self.survival_s, 1),
            "resources_gathered": self.resources_gathered,
            "drop_pod_dismantled": self.drop_pod_dismantled,
            "kills": self.kills,
            "structures_built": self.structures,
            "wall_bumps": self.wall_bumps,
            "manual_ratings": list(self.manual_ratings),
            "final_warning": self.final_warning,
            "breakdown": breakdown,
            "total_score": round(self.score, 1),
        }

    def finish(self, reason: str = "") -> dict[str, Any] | None:
        """Append the current run to the JSONL leaderboard and reset for the next run."""
        if not self._seen:
            return None
        rec = self.record(reason)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        self._bump_base = self._bump_raw
        self._reset()
        return rec


def top_runs(path: Path | None = None, limit: int = 10) -> list[dict[str, Any]]:
    path = path or default_leaderboard_path()
    if not path.exists():
        return []
    runs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("total_score"), (int, float)):
            runs.append(rec)
    runs.sort(key=lambda r: r["total_score"], reverse=True)
    return runs[:limit]


def format_leaderboard(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return "no runs recorded yet"
    lines = [f"{'rank':>4} {'total':>8} {'run_id':<28} {'save':<10} {'survival_s':>10} "
             f"{'resources':>9} {'pod':>3} {'kills':>5} {'structs':>7} {'bumps':>5}"]
    for i, r in enumerate(runs, 1):
        lines.append(f"{i:>4} {r['total_score']:>8} {str(r.get('run_id', '')):<28} "
                     f"{str(r.get('save_name', '')):<10} {r.get('survival_s', 0):>10} "
                     f"{r.get('resources_gathered', 0):>9} {'Y' if r.get('drop_pod_dismantled') else '-':>3} "
                     f"{r.get('kills', 0):>5} {r.get('structures_built', 0):>7} {r.get('wall_bumps', 0):>5}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Show the best Pioneer Autopilot runs")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--path", type=Path, default=None)
    parser.add_argument("--rate", type=int, choices=(1, 2, 3, 4), default=None, help="send a manual rating to the agent")
    parser.add_argument("--url", default=os.environ.get("PIONEER_API_URL", "http://127.0.0.1:8090"))
    args = parser.parse_args(argv)
    if args.rate is not None:
        resp = httpx.post(f"{args.url.rstrip('/')}/api/command", json={"command": f"rate {args.rate}"}, timeout=10.0)
        print(json.dumps(resp.json(), indent=2))
        return 0
    print(format_leaderboard(top_runs(args.path, args.limit)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
