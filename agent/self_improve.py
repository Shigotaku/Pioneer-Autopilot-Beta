"""Per-run self-improvement pass for Pioneer Autopilot (deterministic, 100% offline).

Each agent run records lightweight telemetry (ticks, per-node ore gains and yield, depleted /
0-gain nodes, movement cancellations, game-time stalls, pause/unpause events, task oscillations
such as "get 100 Iron Plate" <-> "get Iron Ingot" with no progress). What it learns is kept in a
small JSON profile that the next run loads at startup:

  * depleted surface deposits are remembered across runs and skipped from startup;
  * permanent nodes that proved productive are remembered and ranked ahead of deposits;
  * oscillating task pairs are recorded (pair, count, reason) with a bounded backoff hint;
  * a few heuristic parameters are tuned within strict min/max bounds.

The learned data NEVER changes ore / inventory caps, the consensus gate, safety rules or
human-like pacing, and it never issues game actions: it only informs node choice ordering,
deposit memory, telemetry cadence and reporting. Every run appends one JSON line to
run_lessons.jsonl. Files are written atomically (temp file + os.replace); corrupt files are
moved aside and replaced by defaults.

Paths: <repo>/agent_state/ by default, overridable with PIONEER_AGENT_STATE_DIR.
Under pytest the default directory is a throw-away temp dir, so tests never touch live state.
PIONEER_SELF_IMPROVE=0 disables the pass entirely.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

PROFILE_NAME = "learned_profile.json"
LESSONS_NAME = "run_lessons.jsonl"
PROFILE_VERSION = 1
DEPOSIT_PREFIX = "BP_ResourceDeposit"

# Tunable heuristics: name -> (default, min, max). None of these is an ore/inventory cap.
PARAM_BOUNDS: dict[str, tuple[float, float, float]] = {
    "telemetry_interval_ticks": (20, 10, 60),   # periodic save cadence (killed runs keep lessons)
    "oscillation_backoff_s": (0, 0, 30),        # advisory cooldown hint for an oscillating pair
    "node_cooldown_s": (30, 15, 90),            # advisory; mirrors mining_recovery.NODE_COOLDOWN_S
    "preferred_node_bonus": (1, 0, 1),          # 1 = rank proven nodes first among equals
}
INT_PARAMS = {"telemetry_interval_ticks", "preferred_node_bonus"}

OSCILLATION_MIN_FLIPS = 6      # A,B,A,B... transitions with zero inventory progress
MAX_LIST = 200


def default_state_dir() -> Path:
    env = os.environ.get("PIONEER_AGENT_STATE_DIR")
    if env:
        return Path(env)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return Path(tempfile.gettempdir()) / f"pioneer_agent_state_pytest_{os.getpid()}"
    return Path(__file__).resolve().parent.parent / "agent_state"


def enabled() -> bool:
    return os.environ.get("PIONEER_SELF_IMPROVE", "1").strip().lower() not in ("0", "false", "off", "no")


def clamp_params(params: dict[str, Any] | None) -> dict[str, float]:
    out: dict[str, float] = {}
    for name, (default, lo, hi) in PARAM_BOUNDS.items():
        val = (params or {}).get(name, default)
        try:
            v = float(val)
        except (TypeError, ValueError):
            v = float(default)
        if v != v:  # NaN
            v = float(default)
        v = min(max(v, lo), hi)
        out[name] = int(round(v)) if name in INT_PARAMS else round(v, 3)
    return out


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def empty_profile() -> dict[str, Any]:
    return {
        "version": PROFILE_VERSION,
        "runs": 0,
        "depleted_deposits": {},
        "proven_nodes": {},
        "oscillations": {},
        "wall_stalls": [],
        "wall_zones": [],
        "combat_encounters": [],
        "danger_zones": [],
        "base_sites": {},
        "params": clamp_params(None),
        "updated_at": None,
    }


def _pair_key(a: str, b: str) -> str:
    return " <-> ".join(sorted((a, b)))


def _inv_signature(state: dict[str, Any]) -> tuple:
    inv = (state.get("pioneer") or {}).get("inventory") or []
    counts: dict[str, int] = {}
    for s in inv:
        try:
            k = str(s.get("item"))
            counts[k] = counts.get(k, 0) + int(s.get("amount", 0))
        except (AttributeError, TypeError, ValueError):
            continue
    return tuple(sorted(counts.items()))


# --------------------------------------------------------------------------- telemetry
@dataclass
class RunTelemetry:
    ticks: int = 0
    started_at: str = field(default_factory=_now)
    started_game_time: float | None = None
    last_game_time: float | None = None
    node_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    depleted_nodes: dict[str, str] = field(default_factory=dict)
    zero_gain_nodes: dict[str, int] = field(default_factory=dict)
    movement_cancellations: int = 0
    movement_stuck: int = 0
    game_stalls: int = 0
    pauses: int = 0
    unpauses: int = 0
    items_gained: dict[str, int] = field(default_factory=dict)
    oscillations: dict[str, dict[str, Any]] = field(default_factory=dict)
    task_transitions: int = 0
    _last_move: str | None = None
    _was_stalled: bool = False
    _last_paused: bool | None = None
    _inv_start: tuple | None = None
    _inv_last: tuple | None = None
    _task_hist: deque = field(default_factory=lambda: deque(maxlen=64))
    _last_task: str | None = None
    _osc_reported: set = field(default_factory=set)

    def observe(self, state: dict[str, Any], task_label: str | None) -> list[str]:
        """Record one planner tick. Returns newly detected oscillation pair keys."""
        self.ticks += 1
        try:
            gt = float(state.get("game_time_seconds"))
        except (TypeError, ValueError):
            gt = None
        if gt is not None:
            if self.started_game_time is None:
                self.started_game_time = gt
            stalled = self.last_game_time is not None and abs(gt - self.last_game_time) <= 1e-3
            if stalled and not self._was_stalled:
                self.game_stalls += 1
            self._was_stalled = stalled
            self.last_game_time = gt

        mv = str((state.get("movement") or {}).get("status", "") or "")
        if mv != self._last_move:
            if mv == "cancelled":
                self.movement_cancellations += 1
            elif mv == "stuck":
                self.movement_stuck += 1
        self._last_move = mv

        paused = bool(state.get("autopilot_paused"))
        if self._last_paused is not None and paused != self._last_paused:
            if paused:
                self.pauses += 1
            else:
                self.unpauses += 1
        self._last_paused = paused

        sig = _inv_signature(state)
        if self._inv_start is None:
            self._inv_start = sig
        self._inv_last = sig

        new: list[str] = []
        if task_label and task_label != self._last_task:
            if self._last_task is not None:
                self.task_transitions += 1
            self._task_hist.append((task_label, sig))
            self._last_task = task_label
            found = self._detect_oscillation()
            if found:
                new.append(found)
        return new

    def _detect_oscillation(self) -> str | None:
        hist = list(self._task_hist)
        if len(hist) < OSCILLATION_MIN_FLIPS + 1:
            return None
        tail = hist[-(OSCILLATION_MIN_FLIPS + 1):]
        labels = [h[0] for h in tail]
        a, b = labels[0], labels[1]
        if a == b or any(lbl != (a if i % 2 == 0 else b) for i, lbl in enumerate(labels)):
            return None
        if len({h[1] for h in tail}) != 1:
            return None  # inventory changed: real progress, not a stuck loop
        key = _pair_key(a, b)
        rec = self.oscillations.setdefault(key, {"pair": sorted((a, b)), "flips": 0, "episodes": 0,
                                                "reason": "task pair alternating with no inventory change"})
        rec["flips"] += 1
        if key not in self._osc_reported:
            self._osc_reported.add(key)
            rec["episodes"] += 1
            return key
        return None

    def note_node_session(self, node_id: str | None, item: str | None, gained: int,
                          game_seconds: float | None, verdict: str | None) -> None:
        if not node_id:
            return
        nid = str(node_id)
        rec = self.node_sessions.setdefault(nid, {"item": item, "sessions": 0, "gained": 0,
                                                 "game_seconds": 0.0, "deposit": nid.startswith(DEPOSIT_PREFIX)})
        rec["sessions"] += 1
        rec["gained"] += max(0, int(gained))
        if game_seconds and game_seconds > 0:
            rec["game_seconds"] += float(game_seconds)
        if gained > 0 and item:
            self.items_gained[item] = self.items_gained.get(item, 0) + int(gained)
        if gained <= 0:
            self.zero_gain_nodes[nid] = self.zero_gain_nodes.get(nid, 0) + 1
        if verdict == "depleted":
            self.depleted_nodes[nid] = "depleted (0 gain or mined-out surface deposit)"

    def summary(self) -> dict[str, Any]:
        nodes = {}
        for nid, rec in self.node_sessions.items():
            secs = rec["game_seconds"]
            nodes[nid] = {**rec, "yield_per_min": round(rec["gained"] / secs * 60.0, 2) if secs > 0 else None}
        gained = dict(self.items_gained)
        return {
            "ticks": self.ticks,
            "started_at": self.started_at,
            "game_seconds": (round(self.last_game_time - self.started_game_time, 1)
                             if self.last_game_time is not None and self.started_game_time is not None else None),
            "node_sessions": nodes,
            "items_gained_mining": gained,
            "depleted_nodes": dict(self.depleted_nodes),
            "zero_gain_nodes": dict(self.zero_gain_nodes),
            "movement_cancellations": self.movement_cancellations,
            "movement_stuck": self.movement_stuck,
            "game_stalls": self.game_stalls,
            "pauses": self.pauses,
            "unpauses": self.unpauses,
            "task_transitions": self.task_transitions,
            "oscillations": {k: dict(v) for k, v in self.oscillations.items()},
        }


# --------------------------------------------------------------------------- improver
class SelfImprover:
    def __init__(self, state_dir: str | os.PathLike | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.profile_path = self.state_dir / PROFILE_NAME
        self.lessons_path = self.state_dir / LESSONS_NAME
        self.clock = clock
        self.telemetry = RunTelemetry()
        self.profile, self.load_note = self._load_profile()
        self.loaded_depleted = dict(self.profile.get("depleted_deposits") or {})
        self._base_profile = json.loads(json.dumps(self.profile))  # profile as loaded; learn() re-merges from it
        self._session_started: dict[str, float] = {}
        self._last_saved_tick = 0
        self._finalized = False
        self._dirty = False
        self.events: list[str] = []
        self._wall_stalls: list[dict[str, Any]] = []
        self._wall_zones: list[dict[str, Any]] | None = None
        self._combat_encounters: list[dict[str, Any]] = []

    # ------------------------------------------------------------- persistence
    def _load_profile(self) -> tuple[dict[str, Any], str]:
        p = self.profile_path
        if not p.exists():
            return empty_profile(), "no learned profile yet (first run)"
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("profile is not an object")
        except (OSError, ValueError) as exc:
            try:
                os.replace(p, p.with_name(p.name + f".corrupt-{int(self.clock())}"))
            except OSError:
                pass
            return empty_profile(), f"learned profile unreadable ({exc.__class__.__name__}); moved aside, using defaults"
        prof = empty_profile()
        for k in ("runs", "depleted_deposits", "proven_nodes", "oscillations", "wall_stalls", "wall_zones",
                  "combat_encounters", "danger_zones", "base_sites",
                  "updated_at"):
            if k in data and isinstance(data[k], type(prof[k])) if prof[k] is not None else k in data:
                prof[k] = data[k]
        prof["depleted_deposits"] = {str(k): str(v) for k, v in (prof["depleted_deposits"] or {}).items()
                                    if str(k).startswith(DEPOSIT_PREFIX)}
        prof["params"] = clamp_params(data.get("params") if isinstance(data.get("params"), dict) else None)
        # keep keys written by other learners (e.g. combat sandbox "combat_tactic") across checkpoints
        for k, v in data.items():
            if k not in prof:
                prof[k] = v
        return prof, "loaded"

    def save_profile(self) -> bool:
        try:
            self.profile["params"] = clamp_params(self.profile.get("params"))
            self.profile["updated_at"] = _now()
            atomic_write_json(self.profile_path, self.profile)
            return True
        except OSError as exc:
            self.events.append(f"profile save failed: {exc}")
            return False

    # ------------------------------------------------------------- startup seeding
    def seed_planner(self, planner: Any) -> str:
        """Pre-seed known depleted deposits and wrap node ranking to prefer proven nodes."""
        seeded = 0
        dep = getattr(planner, "depleted", None)
        if dep is not None:
            for nid, why in self.loaded_depleted.items():
                if nid not in dep.depleted:
                    dep.depleted[nid] = f"learned depleted: {why}"
                    seeded += 1
            try:
                dep.sync_scanner(planner.ore_access, 0.0)
            except Exception:
                pass
        scanner = getattr(planner, "ore_access", None)
        if scanner is not None and not getattr(scanner, "_self_improve_ranked", False):
            base_rank = scanner.rank
            improver = self

            def rank(nodes, pioneer_pos, _base=base_rank):
                ranked = _base(nodes, pioneer_pos)
                return improver.prefer_proven(ranked)

            scanner.rank = rank
            scanner._self_improve_ranked = True
        proven = self.preferred_nodes()
        zones_loaded = 0
        router = getattr(planner, "wall_router", None)
        if router is not None:
            try:
                zones_loaded = router.load_learned(self.profile.get("wall_zones") or [])
            except Exception as exc:
                self.events.append(f"wall zone load error: {exc!r}")
        scanner2 = getattr(planner, "ore_access", None)
        if router is not None and scanner2 is not None:
            for nid in router.learned_unreachable_nodes():
                try:
                    scanner2.mark_unreachable(nid, "learned: wall/cliff detours failed on an earlier run")
                except Exception:
                    pass
        return (f"[learn] {self.load_note}: profile {self.profile_path} | runs so far {self.profile.get('runs', 0)} | "
                f"seeded {seeded} known-depleted deposit(s) | {len(proven)} proven node(s) preferred | "
                f"{len(self.profile.get('oscillations') or {})} known oscillation(s) | "
                f"{zones_loaded} learned wall/cliff spot(s) | params {self.profile['params']}")

    def preferred_nodes(self) -> list[str]:
        proven = self.profile.get("proven_nodes") or {}
        dead = self.profile.get("depleted_deposits") or {}

        def score(nid: str) -> float:
            rec = proven.get(nid) or {}
            y = rec.get("yield_per_min")
            return float(y) if isinstance(y, (int, float)) else float(rec.get("gained", 0))

        return sorted((n for n in proven if n not in dead), key=lambda n: (-score(n), n))

    def prefer_proven(self, ranked: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Stable re-order: proven permanent nodes first (best yield first), surface deposits last.

        Keeps the scanner's own filtering (unreachable / occupied / cliff) intact because it only
        reorders nodes that already passed those checks."""
        if not self.profile.get("params", {}).get("preferred_node_bonus", 1):
            return ranked
        order = {nid: i for i, nid in enumerate(self.preferred_nodes())}

        def key(pair):
            idx, n = pair
            nid = str(n.get("id") or "")
            if nid in order:
                return (0, order[nid], idx)
            return (1, 0, idx)

        return [n for _, n in sorted(enumerate(ranked), key=key)]

    # ------------------------------------------------------------- live observations
    def observe_tick(self, state: dict[str, Any], task_label: str | None) -> None:
        try:
            for key in self.telemetry.observe(state, task_label):
                print(f"[learn] oscillation detected: {key} (no inventory progress)", flush=True)
                self._dirty = True
                self.checkpoint("oscillation")
            interval = int(self.profile["params"]["telemetry_interval_ticks"])
            if self.telemetry.ticks - self._last_saved_tick >= interval:
                self.checkpoint("periodic")
        except Exception as exc:  # learning must never break play
            self.events.append(f"observe error: {exc!r}")

    def note_wall_stall(self, spot: dict[str, Any] | None, node_id: str | None, outcome: str) -> None:
        """Record a wall/cliff bounce stall coordinate (and what the detour router did)."""
        if not spot:
            return
        rec = {"x": round(float(spot.get("x", 0.0))), "y": round(float(spot.get("y", 0.0))),
               "z": round(float(spot.get("z", 0.0))), "node_id": str(node_id) if node_id else None,
               "outcome": outcome, "at": _now()}
        self._wall_stalls.append(rec)
        self.checkpoint("wall_stall")

    def note_wall_events(self, events: list[dict[str, Any]], zones: list[dict[str, Any]]) -> None:
        # Store the router's learned blocked zones (with the detour side/radius that cleared them).
        if not events:
            return
        clean: list[dict[str, Any]] = []
        for z in zones[-40:]:
            try:
                clean.append({"x": round(float(z["x"])), "y": round(float(z["y"])), "z": round(float(z.get("z", 0.0))),
                              "node_id": z.get("node_id"), "stalls": int(z.get("stalls", 0)),
                              "preferred_side": z.get("preferred_side"),
                              "preferred_lateral_cm": z.get("preferred_lateral_cm"),
                              "cleared": int(z.get("cleared", 0)), "failed": list(z.get("failed") or [])[-8:],
                              "unreachable": bool(z.get("unreachable", False)), "updated_at": _now()})
            except (KeyError, TypeError, ValueError):
                continue
        self._wall_zones = clean
        for ev in events:
            z = ev.get("zone") or {}
            print(f"[learn] wall {ev.get('event')}: spot ({float(z.get('x', 0)):.0f}, {float(z.get('y', 0)):.0f})"
                  + (f" side {ev.get('side')} {float(ev.get('lateral_cm') or 0):.0f}cm" if ev.get("side") else "")
                  + (f" node {ev.get('node_id')}" if ev.get("node_id") else ""), flush=True)
        self.checkpoint("wall_" + str(events[-1].get("event")))

    def note_combat(self, encounter: dict[str, Any] | None) -> None:
        """Record a finished combat encounter (creature, location, HP lost, outcome) for danger zones."""
        if not encounter:
            return
        rec = dict(encounter)
        rec["at"] = _now()
        self._combat_encounters.append(rec)
        self.checkpoint("combat")

    @staticmethod
    def _danger_zones(encounters: list[dict[str, Any]], radius_cm: float = 3000.0) -> list[dict[str, Any]]:
        zones: list[dict[str, Any]] = []
        for e in encounters:
            try:
                x, y = float(e["x"]), float(e["y"])
            except (KeyError, TypeError, ValueError):
                continue
            for z in zones:
                if math.hypot(z["x"] - x, z["y"] - y) <= radius_cm:
                    n = z["encounters"]
                    z["x"] = round((z["x"] * n + x) / (n + 1))
                    z["y"] = round((z["y"] * n + y) / (n + 1))
                    z["encounters"] = n + 1
                    z["hp_lost_total"] = round(z["hp_lost_total"] + float(e.get("hp_lost") or 0.0), 1)
                    z["last_outcome"] = e.get("outcome")
                    z["last_seen"] = e.get("at")
                    break
            else:
                zones.append({"x": round(x), "y": round(y), "z": round(float(e.get("z") or 0.0)),
                              "encounters": 1, "hp_lost_total": round(float(e.get("hp_lost") or 0.0), 1),
                              "last_outcome": e.get("outcome"), "last_seen": e.get("at")})
        return zones[-30:]

    def note_session_open(self, node_id: str | None, game_time: float | None) -> None:
        if node_id and game_time is not None:
            self._session_started[str(node_id)] = float(game_time)

    def note_node_session(self, node_id: str | None, item: str | None, gained: int,
                          game_time: float | None, verdict: str | None) -> None:
        try:
            start = self._session_started.pop(str(node_id), None) if node_id else None
            secs = (float(game_time) - start) if (start is not None and game_time is not None) else None
            self.telemetry.note_node_session(node_id, item, gained, secs, verdict)
            if verdict == "depleted" or (gained > 0 and node_id and not str(node_id).startswith(DEPOSIT_PREFIX)):
                self._dirty = True
                self.checkpoint("milestone")
        except Exception as exc:
            self.events.append(f"session error: {exc!r}")

    # ------------------------------------------------------------- learning pass
    def learn(self) -> dict[str, Any]:
        """Merge this run's telemetry into the profile and compute bounded adjustments."""
        t = self.telemetry
        base = self._base_profile
        prof = json.loads(json.dumps(base))  # idempotent: repeated checkpoints never double count
        prof.update({k: v for k, v in self.profile.items() if k == "last_checkpoint"})
        walls = list(base.get("wall_stalls") or []) + list(self._wall_stalls)
        prof["wall_stalls"] = walls[-50:]
        if self._wall_zones is not None:
            prof["wall_zones"] = list(self._wall_zones)
        else:
            prof["wall_zones"] = list(base.get("wall_zones") or prof.get("wall_zones") or [])
        fights = list(base.get("combat_encounters") or []) + list(self._combat_encounters)
        prof["combat_encounters"] = fights[-50:]
        prof["danger_zones"] = self._danger_zones(prof["combat_encounters"])
        self.profile = prof
        changes: list[str] = []
        bottlenecks: list[str] = []

        dep = prof.setdefault("depleted_deposits", {})
        for nid, why in t.depleted_nodes.items():
            if nid.startswith(DEPOSIT_PREFIX) and nid not in dep:
                dep[nid] = why
                changes.append(f"remember depleted deposit {nid}")

        proven = prof.setdefault("proven_nodes", {})
        for nid, rec in t.node_sessions.items():
            if rec["deposit"] or rec["gained"] <= 0:
                continue
            p = proven.setdefault(nid, {"item": rec["item"], "sessions": 0, "gained": 0, "game_seconds": 0.0})
            before = p.get("gained", 0)
            p["sessions"] = int(p.get("sessions", 0)) + rec["sessions"]
            p["gained"] = int(before) + rec["gained"]
            p["game_seconds"] = round(float(p.get("game_seconds", 0.0)) + rec["game_seconds"], 2)
            p["yield_per_min"] = (round(p["gained"] / p["game_seconds"] * 60.0, 2)
                                 if p["game_seconds"] > 0 else None)
            p["last_seen"] = _now()
            if before == 0:
                changes.append(f"prefer proven node {nid} (+{rec['gained']} {rec['item'] or ''})".rstrip())
        for nid in dep:
            proven.pop(nid, None)

        params = clamp_params(prof.get("params"))
        osc = prof.setdefault("oscillations", {})
        for key, rec in t.oscillations.items():
            bottlenecks.append(f"oscillation {key} x{rec['flips']} flips ({rec['reason']})")
            o = osc.setdefault(key, {"pair": rec["pair"], "runs_seen": 0, "total_flips": 0,
                                     "reason": rec["reason"], "backoff_s": 0})
            o["runs_seen"] = int(o.get("runs_seen", 0)) + 1
            o["total_flips"] = int(o.get("total_flips", 0)) + int(rec["flips"])
            o["last_seen"] = _now()
            new_backoff = min(PARAM_BOUNDS["oscillation_backoff_s"][2], 5.0 * o["runs_seen"])
            if new_backoff != o.get("backoff_s"):
                changes.append(f"oscillation backoff hint for {key}: {o.get('backoff_s', 0)}s -> {new_backoff}s")
            o["backoff_s"] = new_backoff
            o["suggested_fix"] = ("crafting needs a Craft Bench / HUB path; the loop is a planning gap, "
                                 "reported for the next code pass") if "Ingot" in key or "Plate" in key else "review"
        if t.oscillations:
            nb = min(PARAM_BOUNDS["oscillation_backoff_s"][2], params["oscillation_backoff_s"] + 5)
            if nb != params["oscillation_backoff_s"]:
                changes.append(f"oscillation_backoff_s {params['oscillation_backoff_s']} -> {nb}")
            params["oscillation_backoff_s"] = nb
        if t.game_stalls >= 3 or t.movement_stuck >= 3:
            nb = min(PARAM_BOUNDS["node_cooldown_s"][2], params["node_cooldown_s"] + 15)
            if nb != params["node_cooldown_s"]:
                changes.append(f"node_cooldown_s {params['node_cooldown_s']} -> {nb}")
            params["node_cooldown_s"] = nb
        if t.game_stalls:
            bottlenecks.append(f"{t.game_stalls} game-time stall(s)")
        if t.movement_stuck:
            bottlenecks.append(f"{t.movement_stuck} movement stuck event(s)")
        if t.zero_gain_nodes:
            bottlenecks.append("0-gain nodes: " + ", ".join(sorted(t.zero_gain_nodes)))
        prof["params"] = clamp_params(params)

        gained = sum(t.items_gained.values())
        score = gained - 5 * sum(r["flips"] for r in t.oscillations.values()) - 2 * t.game_stalls \
            - 3 * len(t.depleted_nodes) - t.movement_stuck
        return {"score": score, "ore_items_gained": dict(t.items_gained), "bottlenecks": bottlenecks,
                "changes_for_next_run": changes}

    def checkpoint(self, reason: str) -> None:
        """Persist what has been learned so far (killed runs keep it). Does not count a finished run."""
        self._last_saved_tick = self.telemetry.ticks
        runs = self.profile.get("runs", 0)
        try:
            self.learn()
            self.profile["runs"] = runs
            self.profile["last_checkpoint"] = {"reason": reason, "at": _now(), "tick": self.telemetry.ticks}
            self.save_profile()
        except Exception as exc:
            self.events.append(f"checkpoint error: {exc!r}")
        self._dirty = False

    def finalize(self, reason: str = "shutdown") -> dict[str, Any] | None:
        if self._finalized:
            return None
        self._finalized = True
        try:
            result = self.learn()
            self.profile["runs"] = int(self.profile.get("runs", 0)) + 1
            self.save_profile()
            entry = {"timestamp": _now(), "reason": reason, "run_number": self.profile["runs"],
                     **result, "telemetry": self.telemetry.summary(),
                     "params_after": self.profile["params"], "events": self.events[-10:]}
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with open(self.lessons_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True) + "\n")
            print(f"[learn] run saved ({reason}): score {result['score']}, gained {result['ore_items_gained']}, "
                  f"changes for next run: {result['changes_for_next_run'] or 'none'}", flush=True)
            return entry
        except Exception as exc:
            print(f"[learn] finalize failed: {exc!r}", flush=True)
            return None
