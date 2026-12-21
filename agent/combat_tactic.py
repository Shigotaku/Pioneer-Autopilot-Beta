"""Combat tactics for the Defender's physical combat, plus loading of sandbox-promoted tactics.

A ``CombatTactic`` bundles every tunable knob of ``CombatController`` (agent/defender.py).
``BASELINE_TACTIC`` reproduces the original hard-coded behaviour exactly (commit 229c2ab), so a
Defender with no promoted tactic behaves as before.

The headless combat sandbox (agent/combat_sandbox.py) writes a promoted tactic into
``learned_profile.json`` under the key `"combat_tactic"` ONLY after it beat the baseline and
passed the survival / live-replay gates. The Defender loads it at startup; anything missing or
out of bounds falls back to the baseline value, so a bad profile can never break live combat.

File format in learned_profile.json::

    "combat_tactic": {"name": "...", "params": {"retreat_hp": 45.0, ...}, "promoted_at": "...", ...}
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any

PROFILE_KEY = "combat_tactic"


@dataclass(frozen=True)
class CombatTactic:
    name: str = "baseline"
    # --- fighting (per planner tick, ~1.5 s) ---
    swings_per_tick: int = 2            # LeftMouseButton taps per combat tick (2 = double zap)
    swing_hold_ms: int = 110
    strafe_mode: str = "alternate"      # alternate | left | right | none (A/D evasion)
    strafe_hold_ms: int = 220
    jump_every_n_ticks: int = 3         # Space every Nth combat tick (0 = never)
    sweep_step_deg: float = 60.0        # look-sweep spacing when the attacker position is unknown
    sweep_start_deg: float = 180.0      # first sweep offset from current yaw (look behind first)
    # --- breaking off ---
    critical_hp: float = 25.0           # HP below this -> retreat immediately
    retreat_hp: float = 35.0            # HP below this while still taking damage (no healing items) -> retreat
    retreat_seconds: float = 7.0
    retreat_distance_cm: float = 2000.0
    retreat_heading_offset_deg: float = 0.0   # rotate the retreat heading (away from straight back)
    retreat_wall_avoid: bool = False    # re-aim the retreat if it stalls against a wall/cliff
    retreat_fight_back: bool = False    # keep swinging the zapper while retreating
    retreat_reaim_after_s: float = 2.0
    # --- ending combat ---
    calm_seconds: float = 6.0
    calm_seconds_no_swings: float = 9.0
    max_combat_seconds: float = 60.0
    reengage_window_s: float = 0.0      # after combat ends, a smaller HP drop within this window re-engages
    # --- preemptive first strike (needs the SML creature bridge: nearby_creatures / hostiles) ---
    preemptive: bool = False            # strike / evade BEFORE taking damage when a hostile is seen
    preemptive_range_cm: float = 1800.0  # hostile within this distance (and within its aggro range) -> act first
    preemptive_hp_margin: float = 15.0  # fight first only if HP >= retreat_hp + margin, else evade / go around
    preemptive_flank_deg: float = 35.0  # close in on the creature at this flank angle off the straight line
    preemptive_evade_alphas: bool = True  # high-threat Alpha Hog / Alpha Stinger: go around instead of striking
    preemptive_evade_distance_cm: float = 2200.0
    preemptive_evade_seconds: float = 8.0
    # --- clean break-off / disengage (Sora: "he don't need to keep fighting") ---
    clean_disengage: bool = True        # stop swinging into empty air, cap retreat swings, end retreat early when safe
    swing_reach_cm: float = 600.0       # only swing when a listed creature is within ~6 m (Zapper reach 400cm + closing step)
    disengage_range_cm: float = 600.0   # listed hostile beyond this (> 6 m) ...
    disengage_no_damage_s: float = 3.5  # ... and no damage for this long -> end combat
    retreat_break_no_damage_s: float = 3.5  # during retreat: no damage for this long -> end retreat and heal
    retreat_swing_burst: int = 4        # max fight-back swings during one retreat
    respawn_grace_s: float = 9.0        # after any respawn: holstered, no combat / ThreatScout interrupts

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def params(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("name", None)
        return d

    def with_changes(self, name: str, **changes: Any) -> "CombatTactic":
        return sanitize_tactic(replace(self, name=name, **changes))


BASELINE_TACTIC = CombatTactic()

# (lo, hi) bounds; values outside are clamped, wrong types fall back to baseline.
TACTIC_BOUNDS: dict[str, tuple[float, float]] = {
    "swings_per_tick": (1, 4),
    "swing_hold_ms": (50, 400),
    "strafe_hold_ms": (0, 1200),
    "jump_every_n_ticks": (0, 10),
    "sweep_step_deg": (15.0, 180.0),
    "sweep_start_deg": (-180.0, 180.0),
    "critical_hp": (5.0, 80.0),
    "retreat_hp": (5.0, 90.0),
    "retreat_seconds": (2.0, 40.0),
    "retreat_distance_cm": (500.0, 8000.0),
    "retreat_heading_offset_deg": (-180.0, 180.0),
    "retreat_reaim_after_s": (0.5, 10.0),
    "calm_seconds": (2.0, 30.0),
    "calm_seconds_no_swings": (2.0, 30.0),
    "max_combat_seconds": (10.0, 180.0),
    "reengage_window_s": (0.0, 30.0),
    "preemptive_range_cm": (600.0, 4000.0),
    "preemptive_hp_margin": (0.0, 60.0),
    "preemptive_flank_deg": (0.0, 80.0),
    "preemptive_evade_distance_cm": (500.0, 6000.0),
    "preemptive_evade_seconds": (2.0, 30.0),
    "swing_reach_cm": (300.0, 800.0),
    "disengage_range_cm": (400.0, 2500.0),
    "disengage_no_damage_s": (1.5, 15.0),
    "retreat_break_no_damage_s": (1.5, 15.0),
    "retreat_swing_burst": (0, 8),
    "respawn_grace_s": (0.0, 30.0),
}
STRAFE_MODES = ("alternate", "left", "right", "none")
_INT_FIELDS = {"swings_per_tick", "swing_hold_ms", "strafe_hold_ms", "jump_every_n_ticks",
               "retreat_swing_burst"}
_BOOL_FIELDS = {"retreat_wall_avoid", "retreat_fight_back", "preemptive", "preemptive_evade_alphas", "clean_disengage"}


def sanitize_tactic(t: CombatTactic) -> CombatTactic:
    changes: dict[str, Any] = {}
    for name, (lo, hi) in TACTIC_BOUNDS.items():
        v = getattr(t, name)
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = float(getattr(BASELINE_TACTIC, name))
        if not math.isfinite(v):
            v = float(getattr(BASELINE_TACTIC, name))
        v = min(max(v, lo), hi)
        changes[name] = int(round(v)) if name in _INT_FIELDS else float(v)
    if t.strafe_mode not in STRAFE_MODES:
        changes["strafe_mode"] = BASELINE_TACTIC.strafe_mode
    for b in _BOOL_FIELDS:
        changes[b] = bool(getattr(t, b))
    return replace(t, **changes)


def tactic_from_params(params: dict[str, Any] | None, name: str = "custom") -> CombatTactic:
    """Build a tactic from a (possibly partial / untrusted) params dict on top of the baseline."""
    known = {f.name for f in fields(CombatTactic)}
    clean = {k: v for k, v in (params or {}).items() if k in known and k != "name"}
    try:
        t = replace(BASELINE_TACTIC, name=str(name), **clean)
    except TypeError:
        t = replace(BASELINE_TACTIC, name=str(name))
    return sanitize_tactic(t)


def default_profile_path() -> Path:
    env = os.environ.get("PIONEER_AGENT_STATE_DIR")
    if env:
        return Path(env) / "learned_profile.json"
    if os.environ.get("PYTEST_CURRENT_TEST"):
        import tempfile
        return Path(tempfile.gettempdir()) / f"pioneer_agent_state_pytest_{os.getpid()}" / "learned_profile.json"
    return Path(__file__).resolve().parent.parent / "agent_state" / "learned_profile.json"


def load_promoted_tactic(path: str | os.PathLike | None = None) -> tuple[CombatTactic, str]:
    """Return (tactic, note). Baseline if nothing promoted or the profile is unreadable."""
    p = Path(path) if path is not None else default_profile_path()
    try:
        if not p.exists():
            return BASELINE_TACTIC, "no learned profile; baseline combat tactic"
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return BASELINE_TACTIC, "learned profile unreadable; baseline combat tactic"
    entry = data.get(PROFILE_KEY) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return BASELINE_TACTIC, "no promoted combat tactic; baseline combat tactic"
    params = entry.get("params") if isinstance(entry.get("params"), dict) else entry
    name = str(entry.get("name") or "promoted")
    return tactic_from_params(params, name=name), f"promoted combat tactic '{name}' loaded from {p}"
