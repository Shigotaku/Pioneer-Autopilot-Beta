"""Poison-gas and environmental hazard avoidance for the PioneerAutopilot agent.

Live, 2026-12-19 ~21:30 CT: the pioneer walked straight into a poison gas cloud near
(-58690, 248924, -3701) and died there with no creature involved. Nothing in the agent
knew about environmental damage-over-time.

This standalone module adds three things, without touching the planner, defender,
health or forage modules (callers wire it in later):

1. Detection (PoisonHazardTracker)
   * Explicit: any nearby_hazards / poison_clouds (also hazards / gas_clouds) list in
     /api/state, or a future bridge flag such as pioneer.in_gas_cloud
     (SML AFGCharacterPlayer::GetIsInGasCloud()).
   * Inferred: 2+ consecutive steady HP drops at roughly 2-7 HP/s while no live
     hostile creature is within melee/projectile range. Creature hits in the live
     logs are ~10 HP single hits, so they break the streak instead of counting.
     A respawn (HP jumps up, or a position teleport) also resets the streak.
2. Instant reverse-out escape (compute_reverse_escape): a target 2500 cm straight
   back along the heading the pioneer entered on, plus an escape away from the cloud
   centre when backing out would not actually leave the zone.
3. Persistent hazard_zones in agent_state/learned_profile.json (record_hazard_zone /
   seed_observed_poison_cloud), written atomically while preserving every other key,
   and compute_hazard_detour(pos, goal, zones) which steers laterally around any known
   poison cloud that blocks the straight path.

SML actor classes for a future read-only C++ bridge (public headers only):
AFGGasPillar (abstract; owns the UFGDotComponent that applies the gas DoT and an
overlap sphere), AFGGasPillarCloud (visual cloud grouping nearby pillars,
mOverlapRadius 8000 cm), and AFGDamageOverTimeVolume. Gas damage types are flagged by
UFGDamageType::mIsGasPointType / mIsGasRadialType.

Everything here is pure computation over telemetry; it issues no game commands itself.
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
from typing import Any, Iterable, Sequence

# --- tuning -----------------------------------------------------------------
POISON_RATE_MIN_HP_S = 2.0     # steady drain band that counts as poison gas
POISON_RATE_MAX_HP_S = 7.0
RATE_TOLERANCE = 0.15         # allow a little telemetry jitter around the band
MIN_CONSECUTIVE_DRAIN_TICKS = 2
HOSTILE_RANGE_CM = 3000.0     # hostile within this range -> HP loss attributed to combat
MAX_SAMPLE_GAP_S = 3.0        # samples further apart than this start a new streak
TELEPORT_CM = 5000.0          # position jump this large between samples = respawn/teleport
ESCAPE_STEP_CM = 2500.0
DEFAULT_ZONE_RADIUS_CM = 2200.0
ZONE_MARGIN_CM = 400.0        # extra clearance kept around a zone when detouring
ZONE_MERGE_CM = 1500.0        # detections within this XY distance merge into one zone
DETOUR_CLEAR_CM = 300.0       # how far past the zone edge the detour waypoint sits
VERTICAL_IGNORE_CM = 3000.0   # zones this far above/below are ignored (bridges, caves)

OBSERVED_POISON_CLOUD = {
    "x": -58690.0,
    "y": 248924.0,
    "z": -3701.0,
    "radius_cm": DEFAULT_ZONE_RADIUS_CM,
    "label": "poison_gas",
    "source": "observed_death_2026-12-19",
}

HAZARD_LIST_KEYS = ("nearby_hazards", "poison_clouds", "hazards", "gas_clouds", "poison_gas")
POISON_WORDS = ("poison", "gas", "toxic")
CREATURE_LIST_KEYS = ("nearby_creatures", "hostiles", "nearby_hostiles", "creatures", "enemies")
IN_GAS_FLAG_KEYS = ("in_gas_cloud", "is_in_gas_cloud", "in_poison_gas", "is_in_poison_gas")

DEFAULT_PROFILE_PATH = os.path.join("agent_state", "learned_profile.json")


# --- small helpers ----------------------------------------------------------
def _num(v: Any, default: float | None = None) -> float | None:
    try:
        if v is None or isinstance(v, bool):
            return default
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _xyz(p: Any) -> tuple[float, float, float] | None:
    """Accept {"x","y","z"}, {"position": {...}} or a 2/3-sequence."""
    if isinstance(p, dict):
        if "position" in p and isinstance(p["position"], (dict, list, tuple)):
            return _xyz(p["position"])
        x, y = _num(p.get("x")), _num(p.get("y"))
        if x is None or y is None:
            return None
        return (x, y, _num(p.get("z"), 0.0) or 0.0)
    if isinstance(p, (list, tuple)) and len(p) >= 2:
        x, y = _num(p[0]), _num(p[1])
        if x is None or y is None:
            return None
        z = _num(p[2], 0.0) if len(p) >= 3 else 0.0
        return (x, y, z or 0.0)
    return None


def _dist2d(a: Sequence[float], b: Sequence[float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _creature_alive(c: dict) -> bool:
    if c.get("alive") is False or c.get("dead") is True or c.get("is_dead") is True:
        return False
    hp = _num(c.get("health"))
    return not (hp is not None and hp <= 0)


def _creature_hostile(c: dict) -> bool:
    for k in ("hostile", "is_hostile", "aggressive"):
        if k in c:
            return bool(c[k])
    kind = str(c.get("kind") or c.get("type") or c.get("disposition") or "").lower()
    if kind in ("passive", "neutral", "friendly"):
        return False
    return True  # unknown creatures are treated as hostile (safer)


def nearest_hostile_distance_cm(state: dict) -> float | None:
    """Distance to the nearest live hostile, or None if none are reported."""
    pioneer = state.get("pioneer") or {}
    pos = _xyz(pioneer.get("position"))
    best: float | None = None
    for key in CREATURE_LIST_KEYS:
        lst = state.get(key)
        if lst is None and isinstance(pioneer, dict):
            lst = pioneer.get(key)
        if not isinstance(lst, list):
            continue
        for c in lst:
            if not isinstance(c, dict) or not _creature_alive(c) or not _creature_hostile(c):
                continue
            d = _num(c.get("distance_cm", c.get("distance")))
            if d is None:
                cp = _xyz(c.get("position"))
                if cp is None or pos is None:
                    continue
                d = _dist2d(cp, pos)
            if best is None or d < best:
                best = d
    if best is None:
        best = _num(state.get("nearest_hostile_distance_cm"))
    return best


def _is_poison_entry(h: Any) -> bool:
    if not isinstance(h, dict):
        return False
    if h.get("poison") is True or h.get("is_poison") is True:
        return True
    text = " ".join(str(h.get(k, "")) for k in ("type", "kind", "label", "class", "name")).lower()
    if not text.strip():
        return True  # untyped entries in a hazard list are assumed hazardous
    if any(w in text for w in ("water", "safe")):
        return False
    return any(w in text for w in POISON_WORDS) or "hazard" in text


def hazards_from_state(state: dict) -> list[dict]:
    """Poison/gas hazards explicitly reported by /api/state (future bridge)."""
    out: list[dict] = []
    for key in HAZARD_LIST_KEYS:
        lst = state.get(key)
        if not isinstance(lst, list):
            continue
        for h in lst:
            if not _is_poison_entry(h):
                continue
            p = _xyz(h)
            if p is None:
                continue
            out.append({
                "x": p[0], "y": p[1], "z": p[2],
                "radius_cm": _num(h.get("radius_cm", h.get("radius")), DEFAULT_ZONE_RADIUS_CM),
                "label": "poison_gas",
                "source": key,
            })
    return out


def in_gas_flag(state: dict) -> bool:
    pioneer = state.get("pioneer") or {}
    for src in (pioneer, state):
        if isinstance(src, dict):
            for k in IN_GAS_FLAG_KEYS:
                if src.get(k) is True:
                    return True
    return False


# --- escape -----------------------------------------------------------------
def _unit_from_heading(heading: Any) -> tuple[float, float] | None:
    """Heading may be a yaw in degrees (UE: 0=+X, 90=+Y) or an (x, y) vector."""
    if heading is None:
        return None
    if isinstance(heading, (list, tuple)) and len(heading) >= 2:
        x, y = _num(heading[0]), _num(heading[1])
        if x is None or y is None:
            return None
        n = math.hypot(x, y)
        return (x / n, y / n) if n > 1e-6 else None
    yaw = _num(heading)
    if yaw is None:
        return None
    r = math.radians(yaw)
    return (math.cos(r), math.sin(r))


def compute_reverse_escape(
    pos: Any,
    entry_heading: Any,
    step_cm: float = ESCAPE_STEP_CM,
    zone: dict | None = None,
) -> dict:
    """Target step_cm straight back along the entry heading.

    If a zone is known and backing straight out would still leave the pioneer inside it
    (for example it wandered deep into the cloud), the escape instead runs straight away
    from the zone centre, far enough to clear the radius plus margin.
    """
    p = _xyz(pos)
    if p is None:
        raise ValueError("pos must have x and y")
    u = _unit_from_heading(entry_heading)
    mode = "reverse"
    c = _xyz(zone) if zone is not None else None
    if u is None:
        if c is not None:
            dx, dy = p[0] - c[0], p[1] - c[1]
            n = math.hypot(dx, dy)
            u = (dx / n, dy / n) if n > 1e-6 else (1.0, 0.0)
            mode = "away_from_center"
        else:
            u = (-1.0, 0.0)
    tx, ty = p[0] - u[0] * step_cm, p[1] - u[1] * step_cm

    if c is not None:
        r = (_num(zone.get("radius_cm"), DEFAULT_ZONE_RADIUS_CM) or DEFAULT_ZONE_RADIUS_CM) + ZONE_MARGIN_CM
        inside_now = _dist2d(p, c) < r
        reverse_inside = _dist2d((tx, ty), c) < r
        if inside_now and reverse_inside:
            dx, dy = p[0] - c[0], p[1] - c[1]
            n = math.hypot(dx, dy)
            ax, ay = (dx / n, dy / n) if n > 1e-6 else (-u[0], -u[1])
            need = max(step_cm, r - n + DETOUR_CLEAR_CM)
            tx, ty = p[0] + ax * need, p[1] + ay * need
            mode = "away_from_center"
    return {"x": tx, "y": ty, "z": p[2], "mode": mode, "step_cm": step_cm}


# --- zones ------------------------------------------------------------------
def normalize_zone(z: Any) -> dict | None:
    p = _xyz(z)
    if p is None:
        return None
    zd = z if isinstance(z, dict) else {}
    out = dict(zd)
    out.update({
        "x": p[0], "y": p[1], "z": p[2],
        "radius_cm": _num(zd.get("radius_cm", zd.get("radius")), DEFAULT_ZONE_RADIUS_CM) or DEFAULT_ZONE_RADIUS_CM,
        "label": zd.get("label") or "poison_gas",
    })
    return out


def load_profile(path: str = DEFAULT_PROFILE_PATH) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def load_hazard_zones(path: str = DEFAULT_PROFILE_PATH) -> list[dict]:
    zones = load_profile(path).get("hazard_zones")
    if not isinstance(zones, list):
        return []
    return [z for z in (normalize_zone(z) for z in zones) if z is not None]


def _atomic_write_json(path: str, data: dict) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".hazard_", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        for attempt in range(10):  # Windows: another writer may briefly hold the file
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _merge_zone_into(zones: list, zone: dict) -> tuple[list, dict]:
    nz = normalize_zone(zone)
    if nz is None:
        raise ValueError("zone must have x and y")
    for i, existing in enumerate(zones):
        ez = normalize_zone(existing)
        if ez is None or ez.get("label") != nz["label"]:
            continue
        if _dist2d((ez["x"], ez["y"]), (nz["x"], nz["y"])) <= ZONE_MERGE_CM:
            merged = dict(existing) if isinstance(existing, dict) else {}
            merged.update({
                "x": ez["x"], "y": ez["y"], "z": ez["z"],
                "radius_cm": max(ez["radius_cm"], nz["radius_cm"]),
                "label": ez["label"],
                "hits": int(_num(merged.get("hits"), 1) or 1) + 1,
                "last_seen": _now_iso(),
            })
            zones[i] = merged
            return zones, merged
    new = dict(nz)
    new.setdefault("hits", 1)
    new.setdefault("first_seen", _now_iso())
    new["last_seen"] = _now_iso()
    zones.append(new)
    return zones, new


def record_hazard_zone(zone: dict, path: str = DEFAULT_PROFILE_PATH) -> dict:
    """Add/merge a poison_gas zone under hazard_zones; every other key is preserved.

    The profile is re-read right before writing so concurrent updates by other modules
    (combat_tactic, danger_zones, ...) are kept.
    """
    profile = load_profile(path)
    zones = profile.get("hazard_zones")
    zones = list(zones) if isinstance(zones, list) else []
    zones, stored = _merge_zone_into(zones, zone)
    profile["hazard_zones"] = zones
    _atomic_write_json(path, profile)
    return stored


def seed_observed_poison_cloud(path: str = DEFAULT_PROFILE_PATH) -> dict:
    """Seed the cloud that killed the pioneer at (-58690, 248924, -3701)."""
    return record_hazard_zone(dict(OBSERVED_POISON_CLOUD), path)


# --- detour -----------------------------------------------------------------
def _segment_circle_hit(a, b, c, r) -> bool:
    """True if segment a->b passes within r of c (XY)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    if L2 < 1e-9:
        return _dist2d(a, c) < r
    t = ((c[0] - a[0]) * dx + (c[1] - a[1]) * dy) / L2
    t = max(0.0, min(1.0, t))
    return math.hypot(a[0] + t * dx - c[0], a[1] + t * dy - c[1]) < r


def _blocking_zone(a, b, zones: Iterable[dict], margin: float) -> dict | None:
    best, best_d = None, None
    for z in zones:
        nz = normalize_zone(z)
        if nz is None or nz.get("label", "poison_gas") != "poison_gas":
            continue
        if abs(nz["z"] - a[2]) > VERTICAL_IGNORE_CM and abs(nz["z"] - b[2]) > VERTICAL_IGNORE_CM:
            continue
        c = (nz["x"], nz["y"])
        if _segment_circle_hit(a, b, c, nz["radius_cm"] + margin):
            d = _dist2d(a, c)
            if best_d is None or d < best_d:
                best, best_d = nz, d
    return best


def compute_hazard_detour(
    pos: Any,
    goal: Any,
    zones: Iterable[dict] | dict | None,
    margin_cm: float = ZONE_MARGIN_CM,
) -> dict:
    """Steer laterally around known poison clouds on the way from pos to goal.

    zones may be a list of zones or a whole learned-profile dict.
    Returns {"detour": bool, "waypoint": {x,y,z}, "side": "left"|"right"|None,
    "zone": zone|None, "reason": str}. When nothing blocks, waypoint == goal.
    """
    a, b = _xyz(pos), _xyz(goal)
    if a is None or b is None:
        raise ValueError("pos and goal must have x and y")
    if isinstance(zones, dict):
        zones = zones.get("hazard_zones") or []
    zlist = [z for z in (normalize_zone(z) for z in (zones or [])) if z is not None]
    goal_pt = {"x": b[0], "y": b[1], "z": b[2]}

    zone = _blocking_zone(a, b, zlist, margin_cm)
    if zone is None:
        return {"detour": False, "waypoint": goal_pt, "side": None, "zone": None, "reason": "clear"}

    c = (zone["x"], zone["y"])
    clear_r = zone["radius_cm"] + margin_cm
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dy)
    if n < 1e-6:
        dx, dy = c[0] - a[0], c[1] - a[1]
        n = math.hypot(dx, dy) or 1.0
    fx, fy = dx / n, dy / n

    # foot of the perpendicular from the cloud centre onto the path line
    t = (c[0] - a[0]) * fx + (c[1] - a[1]) * fy
    foot = (a[0] + fx * t, a[1] + fy * t)
    off = math.hypot(foot[0] - c[0], foot[1] - c[1])
    lateral = math.sqrt(max(clear_r * clear_r - off * off, 0.0)) + DETOUR_CLEAR_CM

    candidates = []
    for side, (lx, ly) in (("left", (-fy, fx)), ("right", (fy, -fx))):
        # keep whatever sideways offset the path already has on this side
        side_off = (foot[0] - c[0]) * lx + (foot[1] - c[1]) * ly
        push = lateral + max(side_off, 0.0) if side_off > 0 else lateral
        wx, wy = foot[0] + lx * push, foot[1] + ly * push
        cost = _dist2d(a, (wx, wy)) + _dist2d((wx, wy), b)
        for other in zlist:
            if other is zone:
                continue
            oc = (other["x"], other["y"])
            orr = other["radius_cm"] + margin_cm
            if _segment_circle_hit(a, (wx, wy), oc, orr) or _segment_circle_hit((wx, wy), b, oc, orr):
                cost += 1e6
        candidates.append((cost, side, wx, wy))

    candidates.sort(key=lambda t_: t_[0])
    _, side, wx, wy = candidates[0]
    return {
        "detour": True,
        "waypoint": {"x": wx, "y": wy, "z": a[2]},
        "side": side,
        "zone": zone,
        "reason": "poison_gas_blocks_path",
    }


def inside_hazard_zone(pos: Any, zones: Iterable[dict] | dict | None, margin_cm: float = 0.0) -> dict | None:
    p = _xyz(pos)
    if p is None:
        return None
    if isinstance(zones, dict):
        zones = zones.get("hazard_zones") or []
    for z in zones or []:
        nz = normalize_zone(z)
        if nz is None:
            continue
        if (_dist2d(p, (nz["x"], nz["y"])) <= nz["radius_cm"] + margin_cm
                and abs(nz["z"] - p[2]) <= VERTICAL_IGNORE_CM):
            return nz
    return None


# --- tracker ----------------------------------------------------------------
@dataclass
class _Sample:
    t: float
    hp: float
    pos: tuple[float, float, float] | None


@dataclass
class PoisonHazardTracker:
    """Feed /api/state snapshots; get back a hazard verdict and escape advice."""

    profile_path: str | None = None          # if set, discovered zones are persisted
    hostile_range_cm: float = HOSTILE_RANGE_CM
    drain_streak: int = 0
    in_hazard: bool = False
    entry_heading: tuple[float, float] | None = None
    entry_pos: tuple[float, float, float] | None = None
    active_zone: dict | None = None
    last_rates: list[float] = field(default_factory=list)
    _samples: deque = field(default_factory=lambda: deque(maxlen=8))
    _last_move_dir: tuple[float, float] | None = None
    _recorded_this_visit: bool = False

    def _movement_heading(self, state: dict) -> Any:
        if self._last_move_dir is not None:
            return self._last_move_dir
        rot = (state.get("pioneer") or {}).get("rotation") or {}
        return rot.get("yaw")

    def _update_move_dir(self, pos) -> None:
        if pos is None:
            return
        for s in reversed(self._samples):
            if s.pos is None:
                continue
            d = _dist2d(s.pos, pos)
            if 30.0 <= d < TELEPORT_CM:
                self._last_move_dir = ((pos[0] - s.pos[0]) / d, (pos[1] - s.pos[1]) / d)
                return

    def reset(self) -> None:
        self.drain_streak = 0
        self.in_hazard = False
        self.entry_heading = None
        self.entry_pos = None
        self.active_zone = None
        self._recorded_this_visit = False
        self.last_rates.clear()

    def update(self, state: dict, known_zones: Iterable[dict] | None = None,
               now: float | None = None) -> dict:
        pioneer = state.get("pioneer") or {}
        hp = _num(pioneer.get("health"))
        pos = _xyz(pioneer.get("position"))
        t = _num(state.get("game_time_seconds"), now if now is not None else time.monotonic())
        dead = pioneer.get("is_dead") is True or (hp is not None and hp <= 0)

        result: dict[str, Any] = {
            "poison_detected": False, "source": None, "drain_streak": self.drain_streak,
            "escape_target": None, "zone": None, "recorded": False,
        }

        if dead:
            self.reset()
            self._samples.clear()
            self._last_move_dir = None
            result["reason"] = "dead"
            return result

        prev = self._samples[-1] if self._samples else None
        heading_before = self._last_move_dir
        self._update_move_dir(pos)

        if prev is not None and hp is not None:
            dt = t - prev.t
            jump = pos is not None and prev.pos is not None and _dist2d(pos, prev.pos) > TELEPORT_CM
            if hp > prev.hp + 0.5 or jump or dt <= 0 or dt > MAX_SAMPLE_GAP_S:
                self.drain_streak = 0  # healed / respawned / teleported / stale
                self.last_rates.clear()
            else:
                drop = prev.hp - hp
                if drop > 0.05:
                    rate = drop / dt
                    hostile_d = nearest_hostile_distance_cm(state)
                    hostile_near = hostile_d is not None and hostile_d <= self.hostile_range_cm
                    lo = POISON_RATE_MIN_HP_S * (1 - RATE_TOLERANCE)
                    hi = POISON_RATE_MAX_HP_S * (1 + RATE_TOLERANCE)
                    if lo <= rate <= hi and not hostile_near:
                        self.drain_streak += 1
                        self.last_rates.append(rate)
                    else:
                        self.drain_streak = 0
                        self.last_rates.clear()
                # no drop: keep the streak but don't advance it (poll faster than the DoT tick)

        if hp is not None:
            self._samples.append(_Sample(t, hp, pos))

        explicit = hazards_from_state(state)
        flag = in_gas_flag(state)
        if known_zones is not None:
            zones = list(known_zones)
        elif self.profile_path:
            zones = load_hazard_zones(self.profile_path)
        else:
            zones = []
        inside_known = inside_hazard_zone(pos, zones) if pos is not None else None

        source = None
        if pos is not None and any(
                _dist2d(pos, (h["x"], h["y"])) <= (h["radius_cm"] or DEFAULT_ZONE_RADIUS_CM) for h in explicit):
            source = "state_hazard_list"
        elif flag:
            source = "state_gas_flag"
        elif self.drain_streak >= MIN_CONSECUTIVE_DRAIN_TICKS:
            source = "steady_hp_drain"
        elif inside_known is not None:
            source = "known_hazard_zone"

        if source is None:
            if self.in_hazard:
                self.reset()  # got out of the cloud
            result["drain_streak"] = self.drain_streak
            return result

        if not self.in_hazard:
            self.in_hazard = True
            # heading the pioneer was travelling on as it entered
            self.entry_heading = _unit_from_heading(heading_before or self._movement_heading(state))
            self.entry_pos = prev.pos if (prev is not None and prev.pos is not None) else pos
        result["poison_detected"] = True
        result["source"] = source
        result["drain_streak"] = self.drain_streak

        zone = inside_known
        if zone is None and explicit and pos is not None:
            zone = min(explicit, key=lambda h: _dist2d(pos, (h["x"], h["y"])))
        if zone is None and pos is not None:
            ep = self.entry_pos or pos
            zone = {"x": ep[0], "y": ep[1], "z": ep[2], "radius_cm": DEFAULT_ZONE_RADIUS_CM,
                    "label": "poison_gas", "source": source}
        self.active_zone = zone
        result["zone"] = zone

        if pos is not None:
            # reverse along the entry heading; only fall back to "away from centre" for a
            # zone whose centre is actually known (explicit list or remembered zone)
            known_center = zone if source in ("state_hazard_list", "known_hazard_zone") else None
            result["escape_target"] = compute_reverse_escape(pos, self.entry_heading, zone=known_center)

        if self.profile_path and zone is not None and not self._recorded_this_visit:
            record_hazard_zone(zone, self.profile_path)
            self._recorded_this_visit = True
            result["recorded"] = True
        return result


def advise(state: dict, tracker: PoisonHazardTracker, goal: Any = None,
           known_zones: Iterable[dict] | None = None) -> dict:
    """Convenience for callers: escape if in gas, otherwise detour around known zones."""
    res = tracker.update(state, known_zones=known_zones)
    res["detour"] = None
    if not res["poison_detected"] and goal is not None:
        pos = _xyz((state.get("pioneer") or {}).get("position"))
        if known_zones is not None:
            zones = list(known_zones)
        elif tracker.profile_path:
            zones = load_hazard_zones(tracker.profile_path)
        else:
            zones = []
        if pos is not None:
            res["detour"] = compute_hazard_detour(pos, goal, zones)
    return res


if __name__ == "__main__":  # seed helper: python -m agent.hazard_avoidance --seed
    import argparse
    ap = argparse.ArgumentParser(description="Poison gas hazard avoidance helpers")
    ap.add_argument("--seed", action="store_true", help="seed the observed poison cloud")
    ap.add_argument("--profile", default=DEFAULT_PROFILE_PATH)
    a = ap.parse_args()
    if a.seed:
        print(json.dumps(seed_observed_poison_cloud(a.profile)))
    print(json.dumps(load_hazard_zones(a.profile), indent=1))
