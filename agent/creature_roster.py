"""Dynamic creature roster built from live /api/state telemetry and combat logs.

Reads the read-only creature telemetry exposed by the SML bridge
(``nearby_creatures`` / ``hostiles`` and ``creature_roster``) plus the live combat
logs (``agent-v21-live.log`` / ``learned_profile.json``), catalogs every creature
class actually discovered at runtime (no hardcoded creature list), ranks them by
encounter frequency, damage and proximity, and writes ``agent_state/creature_roster.json``
for the combat sandbox to ingest.
"""
from __future__ import annotations

import argparse
import json
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

CREATURE_LIST_KEYS = ("nearby_creatures", "hostiles", "creatures", "nearby_hostiles")
UNKNOWN_MARKERS = ("unknown", "none", "")

DEFAULT_WEIGHTS = {
    "encounters": 3.0,
    "damage": 0.1,
    "nearby": 0.5,
    "world_count": 0.2,
    "proximity": 2.0,
}
PROXIMITY_SCALE_CM = 5000.0


def normalize_class_name(name: Any) -> str | None:
    """Return a clean class name, or None for unknown/placeholder labels."""
    if not isinstance(name, str):
        return None
    text = name.strip()
    if text.lower() in UNKNOWN_MARKERS or text.lower().startswith("unknown"):
        return None
    return text


def creature_class_of(creature: dict[str, Any]) -> str | None:
    for key in ("class_name", "class", "type", "creature_type", "creature", "kind"):
        name = normalize_class_name(creature.get(key))
        if name:
            return name
    return None


def creatures_from_state(state: dict[str, Any]) -> list[dict[str, Any]]:
    pioneer = state.get("pioneer") if isinstance(state.get("pioneer"), dict) else {}
    for container in (state, pioneer):
        for key in CREATURE_LIST_KEYS:
            value = container.get(key)
            if isinstance(value, list):
                return [c for c in value if isinstance(c, dict)]
    return []


def roster_from_state(state: dict[str, Any]) -> dict[str, int]:
    roster = state.get("creature_roster")
    out: dict[str, int] = {}
    if isinstance(roster, dict):
        items = roster.items()
        for key, value in items:
            name = normalize_class_name(key)
            if name:
                try:
                    out[name] = int(value)
                except (TypeError, ValueError):
                    out[name] = 0
    elif isinstance(roster, list):
        for entry in roster:
            if isinstance(entry, dict):
                name = creature_class_of(entry)
                if name:
                    try:
                        out[name] = int(entry.get("count", entry.get("world_count", 0)))
                    except (TypeError, ValueError):
                        out[name] = 0
    return out


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _new_entry(name: str) -> dict[str, Any]:
    return {
        "class_name": name,
        "world_count": 0,
        "snapshots_seen": 0,
        "nearby_observations": 0,
        "hostile_observations": 0,
        "targeting_observations": 0,
        "min_distance_cm": None,
        "encounters": 0,
        "damage_taken": 0.0,
        "outcomes": {},
        "sources": [],
    }


def _add_source(entry: dict[str, Any], source: str) -> None:
    if source not in entry["sources"]:
        entry["sources"].append(source)


def catalog_states(states: Iterable[dict[str, Any]], catalog: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    catalog = catalog if catalog is not None else {}
    for state in states:
        if not isinstance(state, dict):
            continue
        seen_here: set[str] = set()
        for name, count in roster_from_state(state).items():
            entry = catalog.setdefault(name, _new_entry(name))
            entry["world_count"] = max(entry["world_count"], count)
            _add_source(entry, "creature_roster")
            seen_here.add(name)
        for creature in creatures_from_state(state):
            name = creature_class_of(creature)
            if not name:
                continue
            entry = catalog.setdefault(name, _new_entry(name))
            entry["nearby_observations"] += 1
            _add_source(entry, "nearby_creatures")
            seen_here.add(name)
            if creature.get("passive") is False or creature.get("hostile") is True:
                entry["hostile_observations"] += 1
            if creature.get("targeting_pioneer") is True or _num(creature.get("aggro")) > 0:
                entry["targeting_observations"] += 1
            dist = creature.get("distance")
            if isinstance(dist, (int, float)) and math.isfinite(dist):
                if entry["min_distance_cm"] is None or dist < entry["min_distance_cm"]:
                    entry["min_distance_cm"] = float(dist)
        for name in seen_here:
            catalog[name]["snapshots_seen"] += 1
    return catalog


def load_profile_encounters(profile: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(profile, dict):
        return []
    encounters = profile.get("combat_encounters")
    return [e for e in encounters if isinstance(e, dict)] if isinstance(encounters, list) else []


_LOG_END_RE = re.compile(r"\[combat\]\s*END:.*outcome\s+(?P<outcome>\w+).*HP lost\s+(?P<hp>[0-9.]+)", re.I)
_LOG_CREATURE_RE = re.compile(r"creature[=:]\s*(?P<name>[A-Za-z0-9_]+)", re.I)


def parse_combat_log(text: str) -> list[dict[str, Any]]:
    """Extract combat END records from the live log. Creature names are only taken
    when the log actually names one; otherwise they stay unknown."""
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        m = _LOG_END_RE.search(line)
        if not m:
            continue
        rec: dict[str, Any] = {"outcome": m.group("outcome"), "hp_lost": _num(m.group("hp"))}
        c = _LOG_CREATURE_RE.search(line)
        if c:
            rec["creature"] = c.group("name")
        out.append(rec)
    return out


def catalog_encounters(encounters: Iterable[dict[str, Any]], catalog: dict[str, dict[str, Any]], source: str = "combat_encounters") -> dict[str, Any]:
    """Attribute combat encounters to creature classes. Encounters whose creature is
    unknown are counted separately and never invented into a class."""
    unknown: dict[str, Any] = {"unknown_encounters": 0, "unknown_damage": 0.0}
    for enc in encounters:
        name = None
        for key in ("creature_classes", "creatures"):
            value = enc.get(key)
            if isinstance(value, list) and value:
                names = [creature_class_of(v) if isinstance(v, dict) else normalize_class_name(v) for v in value]
                names = [n for n in names if n]
                if names:
                    name = names[0]
                    for extra in names[1:]:
                        _record_encounter(catalog, extra, enc, source)
                break
        if name is None:
            name = normalize_class_name(enc.get("creature")) or normalize_class_name(enc.get("creature_class"))
        if name is None:
            unknown["unknown_encounters"] += 1
            unknown["unknown_damage"] += _num(enc.get("hp_lost"))
            continue
        _record_encounter(catalog, name, enc, source)
    return unknown


def _record_encounter(catalog: dict[str, dict[str, Any]], name: str, enc: dict[str, Any], source: str) -> None:
    entry = catalog.setdefault(name, _new_entry(name))
    entry["encounters"] += 1
    entry["damage_taken"] += _num(enc.get("hp_lost"))
    outcome = str(enc.get("outcome") or "unknown")
    entry["outcomes"][outcome] = entry["outcomes"].get(outcome, 0) + 1
    _add_source(entry, source)


def rank_catalog(catalog: dict[str, dict[str, Any]], weights: dict[str, float] | None = None) -> list[dict[str, Any]]:
    w = dict(DEFAULT_WEIGHTS)
    if weights:
        w.update(weights)
    ranked = []
    for entry in catalog.values():
        prox = 0.0
        if entry["min_distance_cm"] is not None:
            prox = 1.0 / (1.0 + entry["min_distance_cm"] / PROXIMITY_SCALE_CM)
        score = (
            w["encounters"] * entry["encounters"]
            + w["damage"] * entry["damage_taken"]
            + w["nearby"] * entry["nearby_observations"]
            + w["world_count"] * entry["world_count"]
            + w["proximity"] * prox * (entry["nearby_observations"] > 0)
        )
        item = dict(entry)
        item["damage_taken"] = round(item["damage_taken"], 2)
        item["score"] = round(score, 3)
        ranked.append(item)
    ranked.sort(key=lambda e: (-e["score"], e["class_name"]))
    for i, item in enumerate(ranked, 1):
        item["rank"] = i
    return ranked


def build_roster(
    states: Iterable[dict[str, Any]] = (),
    profile: dict[str, Any] | None = None,
    log_texts: Iterable[str] = (),
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    states = list(states)
    catalog = catalog_states(states)
    profile_enc = load_profile_encounters(profile)
    unknown = catalog_encounters(profile_enc, catalog, "learned_profile")
    log_enc: list[dict[str, Any]] = []
    for text in log_texts:
        log_enc.extend(parse_combat_log(text))
    # The profile is the structured record; only use log records if the profile has none,
    # so the same fight is not counted twice.
    if not profile_enc and log_enc:
        unknown = catalog_encounters(log_enc, catalog, "live_log")
    ranked = rank_catalog(catalog, weights)
    return {
        "version": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "snapshots": len(states),
        "class_count": len(ranked),
        "classes": ranked,
        "unattributed_encounters": {
            "count": unknown["unknown_encounters"],
            "damage_taken": round(unknown["unknown_damage"], 2),
            "note": "combat encounters recorded before /api/state exposed creature classes",
        },
        "weights": dict(DEFAULT_WEIGHTS, **(weights or {})),
    }


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def load_snapshots(paths: Iterable[Path]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in paths:
        data = _read_json(path)
        if isinstance(data, dict) and isinstance(data.get("snapshots"), list):
            out.extend(s for s in data["snapshots"] if isinstance(s, dict))
        elif isinstance(data, list):
            out.extend(s for s in data if isinstance(s, dict))
        elif isinstance(data, dict):
            out.append(data)
    return out


def fetch_state(url: str, timeout: float = 5.0) -> dict[str, Any] | None:
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def write_roster(roster: dict[str, Any], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(json.dumps(roster, indent=2) + "\n", encoding="utf-8")
    tmp.replace(out_path)


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(description="Build the dynamic creature roster JSON.")
    ap.add_argument("--state-url", default="http://127.0.0.1:8090/api/state")
    ap.add_argument("--no-live", action="store_true", help="do not query the live /api/state")
    ap.add_argument("--snapshot", action="append", default=[], help="saved /api/state JSON (repeatable)")
    ap.add_argument("--profile", default=str(root / "agent_state" / "learned_profile.json"))
    ap.add_argument("--log", action="append", default=None, help="combat log (repeatable)")
    ap.add_argument("--out", default=str(root / "agent_state" / "creature_roster.json"))
    args = ap.parse_args(argv)

    states = load_snapshots(Path(p) for p in args.snapshot)
    if not args.no_live:
        live = fetch_state(args.state_url)
        if live:
            states.append(live)
    profile = _read_json(Path(args.profile))
    log_paths = args.log if args.log is not None else [str(root.parent / "agent-v21-live.log")]
    logs = []
    for lp in log_paths:
        try:
            logs.append(Path(lp).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    roster = build_roster(states, profile if isinstance(profile, dict) else None, logs)
    write_roster(roster, Path(args.out))
    print(f"creature roster: {roster['class_count']} classes from {roster['snapshots']} snapshots -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
