"""ThreatScout: dedicated always-on threat watcher, separate from Builder and Defender.

Every planner tick the Defender asks ThreatScout to scan the SML creature bridge lists
(nearby_creatures / hostiles, commit 5e05395). The moment an alive hostile is inside the
watch range, ThreatScout raises an interrupt: whatever task the pioneer is doing (mining,
travel, building) is cancelled with the non-pausing /api/autopilot cancel + E release, and the
Defender is sent straight at that creature with the preemptive first-strike Zapper tactic.

ThreatScout never presses attack keys itself and never opens menus; it only watches and hands
the target to the Defender. Read-only CLI lookout (no inputs at all)::

    python -m agent.threat_scout            # polls /api/state and prints sightings
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

WATCH_KEYS = ("nearby_creatures", "hostiles", "nearby_hostiles", "creatures", "enemies", "nearby_enemies")

# Typical AFGCreature aggro radii (cm) used by the combat sandbox; a hostile farther away than its
# own aggro range has not noticed the pioneer, so the scout does not charge it from across the map.
AGGRO_RANGE_CM: tuple[tuple[str, float], ...] = (
    ("hatcher", 6000.0),
    ("crab", 6000.0),
    ("spitter", 4000.0),
    ("alpha hog", 3500.0),
    ("alphahog", 3500.0),
    ("hog", 3000.0),
    ("baby", 2500.0),
    ("stinger", 3000.0),
)
DEFAULT_AGGRO_CM = 3000.0


def creature_label(c: dict[str, Any]) -> str:
    return str(c.get("type") or c.get("class_name") or c.get("creature_type") or c.get("name")
               or c.get("id") or "creature")


def is_alive_hostile(c: dict[str, Any]) -> bool:
    if c.get("hostile") is False or c.get("passive") is True:
        return False
    if c.get("alive") is False or c.get("dead") is True or c.get("is_dead") is True:
        return False
    try:
        if "health" in c and float(c["health"]) <= 0:
            return False
    except (TypeError, ValueError):
        pass
    return isinstance(c.get("position"), dict)


def is_high_threat(c: dict[str, Any]) -> bool:
    """Alpha Hog / Alpha Stinger (and any 'alpha' creature): do not pick a preemptive fight."""
    low = creature_label(c).lower().replace("_", " ")
    return "alpha" in low


def aggro_range_cm(c: dict[str, Any]) -> float:
    low = creature_label(c).lower().replace("_", " ")
    for key, rng in AGGRO_RANGE_CM:
        if key in low:
            return rng
    return DEFAULT_AGGRO_CM


def watch_list_from_state(state: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]]]:
    """Merge every creature list the bridge exposes (nearby_creatures and hostiles are the same
    enumeration in 5e05395). Returns (field names joined, creatures) or (None, [])."""
    pioneer = state.get("pioneer") if isinstance(state.get("pioneer"), dict) else {}
    found: list[str] = []
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for container in (state, pioneer):
        for key in WATCH_KEYS:
            lst = container.get(key)
            if not isinstance(lst, list):
                continue
            found.append(key)
            for i, c in enumerate(lst):
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or f"{key}:{i}:{c.get('position')}")
                if cid in seen:
                    continue
                seen.add(cid)
                merged.append(c)
    return ("+".join(dict.fromkeys(found)) if found else None), merged


@dataclass
class ThreatSighting:
    creature: dict[str, Any]
    distance_cm: float
    label: str
    high_threat: bool
    field: str
    watch_range_cm: float
    others: int = 0

    @property
    def creature_id(self) -> str:
        return str(self.creature.get("id") or self.label)


@dataclass
class ThreatScout:
    """Always-on watcher. ``scan`` is cheap and side-effect free apart from its own counters."""

    watch_range_cm: float = 1800.0
    respect_aggro_range: bool = True
    scans: int = 0
    sightings: int = 0
    interrupts: int = 0
    last_sighting: ThreatSighting | None = None
    log: list[str] = field(default_factory=list)

    def scan(self, state: dict[str, Any], watch_range_cm: float | None = None) -> ThreatSighting | None:
        self.scans += 1
        rng = float(watch_range_cm if watch_range_cm is not None else self.watch_range_cm)
        fieldname, creatures = watch_list_from_state(state)
        if fieldname is None:
            return None
        pos = ((state.get("pioneer") or {}).get("position") or {})
        px, py, pz = float(pos.get("x", 0.0)), float(pos.get("y", 0.0)), float(pos.get("z", 0.0))
        hits: list[tuple[float, dict[str, Any]]] = []
        for c in creatures:
            if not is_alive_hostile(c):
                continue
            cp = c["position"]
            d = math.sqrt((float(cp.get("x", 0)) - px) ** 2 + (float(cp.get("y", 0)) - py) ** 2
                          + (float(cp.get("z", 0)) - pz) ** 2)
            limit = min(rng, aggro_range_cm(c)) if self.respect_aggro_range else rng
            if d <= limit:
                hits.append((d, c))
        if not hits:
            self.last_sighting = None
            return None
        hits.sort(key=lambda h: h[0])
        d, c = hits[0]
        s = ThreatSighting(creature=c, distance_cm=d, label=creature_label(c), high_threat=is_high_threat(c),
                           field=fieldname, watch_range_cm=rng, others=len(hits) - 1)
        self.sightings += 1
        self.last_sighting = s
        return s


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    import time
    import urllib.request

    ap = argparse.ArgumentParser(description="Read-only ThreatScout lookout over the SML creature bridge")
    ap.add_argument("--state-url", default="http://127.0.0.1:8090/api/state")
    ap.add_argument("--range-cm", type=float, default=1800.0)
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)
    scout = ThreatScout(watch_range_cm=args.range_cm)
    while True:
        try:
            with urllib.request.urlopen(args.state_url, timeout=3) as resp:
                state = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            print(f"[threat-scout] state unavailable: {exc}", flush=True)
            state = {}
        fieldname, _creatures = watch_list_from_state(state)
        s = scout.scan(state, args.range_cm)
        if fieldname is None:
            print("[threat-scout] no nearby_creatures/hostiles in /api/state (creature bridge DLL not loaded)",
                  flush=True)
        elif s is not None:
            print(f"[threat-scout] HOSTILE SPOTTED: {s.label} at {s.distance_cm:.0f}cm"
                  f"{' (high threat)' if s.high_threat else ''} +{s.others} more -> interrupt + preemptive strike",
                  flush=True)
        if args.once:
            return 0
        time.sleep(max(0.1, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
