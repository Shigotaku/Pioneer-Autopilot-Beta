"""Headless combat sandbox for the PioneerAutopilot Defender.

Practice Satisfactory fights against dummy creatures without a live game, replay the real
encounters from the live agent log, score combat tactics, and promote a tactic to the live
Defender ONLY when it beats the current baseline and passes the survival / live-replay gates.

The sandbox drives the *actual* ``agent.defender.DefenderAgent`` / ``CombatController`` through a
headless client shim that speaks the same mod API surface the Defender uses live
(POST /api/input/key, /api/autopilot cancel, /api/action/move, /api/physical/look), so whatever
wins here is literally the code that runs in the game.

Run a tournament::

    python -m agent.combat_sandbox                       # uses agent-v21-live.log if found
    python -m agent.combat_sandbox --log path/to.log --episodes 16
    python -m agent.combat_sandbox --promote             # write winner to learned_profile.json if gated

All creature / weapon / pioneer numbers live in the config dataclasses below so verified
wiki / SML-header values can be swapped in one place.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import contextlib
import io
import json
import math
import os
import random
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from agent.combat_tactic import (BASELINE_TACTIC, PROFILE_KEY, CombatTactic, default_profile_path,
                                 load_promoted_tactic)
from agent.defender import DefenderAgent
from agent.shared_memory import SharedMemory

# =====================================================================================
# Parameterized game mechanics (verified Satisfactory 1.2 wiki + SML C++ header values)
# =====================================================================================


@dataclass(frozen=True)
class XenoZapperStats:
    damage: float = 5.0
    reach_cm: float = 400.0
    cone_half_deg: float = 50.0           # swing hit arc either side of facing (sandbox assumption)
    second_swing_min_delay_s: float = 0.3  # AFGEquipmentStunSpear mSecondSwingMinDelay
    second_swing_max_delay_s: float = 0.7  # mSecondSwingMaxDelay
    second_swing_cooldown_s: float = 0.7   # mSecondSwingUseCoolDown
    swing_interval_s: float = 0.35        # spacing of consecutive taps issued in one tick (in combo window)
    first_swing_recovery_s: float = 0.9   # gap before a fresh first swing after a combo (assumption)


@dataclass(frozen=True)
class PioneerStats:
    max_hp: float = 100.0
    run_speed_cm_s: float = 550.0         # sandbox assumption (human_nav cruise ~600)
    strafe_speed_cm_s: float = 450.0
    jump_air_s: float = 0.6
    body_radius_cm: float = 45.0
    regen_delay_s: float = 5.0            # no regen until 5 s without damage
    regen_fast_hp_s: float = 1.25         # up to 30 HP
    regen_fast_cap: float = 30.0
    regen_slow_hp_s: float = 0.1          # above 30 HP
    tick_s: float = 1.5                   # planner tick interval (live --interval default)


@dataclass(frozen=True)
class AggroModel:
    """AFGCreature aggro meter (SML headers)."""
    meter_max: float = 100.0
    fight_threshold: float = 75.0
    instant_see_cm: float = 500.0         # sees anything within 5 m instantly
    decay_per_s_when_unseen: float = 5.0   # decays only while the target is NOT visible
    gain_per_s_visible: float = 40.0      # sandbox assumption
    lose_interest_after_s: float = 12.0   # give up after aggro stays below fight threshold this long


@dataclass(frozen=True)
class CreatureStats:
    name: str
    hp: float
    damage: float                         # primary attack damage
    alt_damage: float = 0.0               # secondary attack (bite / leap), 0 = none
    style: str = "charge"                 # charge | ranged | dive | melee | hatcher
    aggro_range_cm: float = 3000.0
    speed_cm_s: float = 650.0
    attack_range_cm: float = 220.0
    charge_speed_cm_s: float = 2000.0     # UFGCreatureActionCharge speed
    charge_trigger_cm: float = 1400.0
    action_cooldown_s: float = 5.0        # UFGAction mActionCooldown
    action_recovery_s: float = 1.0        # UFGAction mActionRecoveryTime
    charge_hit_cooldown_s: float = 1.0
    knockback_cm: float = 0.0             # UFGCreatureActionCharge knockback 1500
    knockback_vertical: float = 0.0       # + 800 vertical
    can_be_stunned: bool = True
    stun_hits: int = 2                    # zapper hits (within stun window) to stun; sandbox assumption
    stun_duration_s: float = 1.0          # mStunDamageDuration
    stun_cooldown_s: float = 5.0          # mStunDamageCooldownDuration
    leash_cm: float = 7000.0
    breaks_aggro_on_los_loss: bool = False
    predictive_aim: bool = False


CREATURES: dict[str, CreatureStats] = {
    "fluffy_tailed_hog": CreatureStats(
        name="Fluffy-tailed Hog", hp=20.0, damage=10.0, style="charge", aggro_range_cm=3000.0,
        speed_cm_s=700.0, knockback_cm=1500.0, knockback_vertical=800.0, breaks_aggro_on_los_loss=True),
    "alpha_hog": CreatureStats(
        name="Alpha Hog", hp=60.0, damage=20.0, alt_damage=30.0, style="charge", aggro_range_cm=3500.0,
        speed_cm_s=720.0, knockback_cm=1500.0, knockback_vertical=800.0, breaks_aggro_on_los_loss=True),
    "plasma_spitter_desert": CreatureStats(
        name="Desert Plasma Spitter", hp=20.0, damage=13.0, alt_damage=8.0, style="ranged",
        aggro_range_cm=4000.0, speed_cm_s=300.0, attack_range_cm=2500.0, predictive_aim=True),
    "plasma_spitter_aquatic": CreatureStats(
        name="Aquatic Plasma Spitter", hp=25.0, damage=13.0, alt_damage=8.0, style="ranged",
        aggro_range_cm=4000.0, speed_cm_s=300.0, attack_range_cm=2500.0, predictive_aim=True),
    "plasma_spitter_forest": CreatureStats(
        name="Forest/Red Plasma Spitter", hp=30.0, damage=13.0, alt_damage=8.0, style="ranged",
        aggro_range_cm=4000.0, speed_cm_s=300.0, attack_range_cm=2500.0, predictive_aim=True),
    "flying_crab_hatcher": CreatureStats(
        name="Flying Crab Hatcher", hp=20.0, damage=0.0, style="hatcher", aggro_range_cm=6000.0,
        speed_cm_s=0.0),
    "flying_crab": CreatureStats(
        name="Flying Crab", hp=1.0, damage=10.0, style="dive", aggro_range_cm=6000.0, speed_cm_s=900.0),
    "baby_stinger": CreatureStats(
        name="Baby Stinger", hp=10.0, damage=10.0, alt_damage=5.0, style="melee", aggro_range_cm=2500.0,
        speed_cm_s=600.0),
    "alpha_stinger": CreatureStats(
        name="Alpha Stinger", hp=50.0, damage=30.0, alt_damage=50.0, style="melee", aggro_range_cm=3000.0,
        speed_cm_s=650.0),
}

ZAPPER = XenoZapperStats()
PIONEER = PioneerStats()
AGGRO = AggroModel()

DT = 0.05  # physics step


# =====================================================================================
# Live-log encounter parsing
# =====================================================================================

_TICK = re.compile(r"\[tick (\d+)\] t=([\d.]+) pos=\(([-\d.]+),([-\d.]+),([-\d.]+)\) move=(\w+).*?health=(\w+)")
_ENGAGE = re.compile(r"\[combat\] ENGAGE: HP dropped ([\d.]+) \(([\d.]+) -> ([\d.]+)\); interrupted (\w+)")
_FIGHT = re.compile(r"\[combat\] fighting: HP ([\d.]+), swings (\d+)")
_END = re.compile(r"\[combat\] END: (.*?); outcome (\w+); HP lost ([\d.]+), swings (\d+)")
_RETREAT = re.compile(r"\[combat\] (?:HP ([\d.]+) and still taking damage.*retreating|HP critical \(([\d.]+)\).*retreating)")


@dataclass
class LiveEncounter:
    index: int
    hp_before: float
    hp_after_hit: float
    hit_damage: float
    interrupted: str
    outcome: str = ""
    end_reason: str = ""
    hp_lost: float = 0.0
    swings: int = 0
    retreated: bool = False
    retreat_hp: float | None = None
    hp_samples: list[float] = field(default_factory=list)
    start_pos: tuple[float, float, float] | None = None
    end_pos: tuple[float, float, float] | None = None
    start_t: float | None = None
    wall_events: int = 0
    stuck_after: bool = False
    move_status_after: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_live_log(text: str) -> list[LiveEncounter]:
    """Extract combat encounters (HP drops, outcomes, positions, wall/stuck context) from a live log."""
    encounters: list[LiveEncounter] = []
    last_tick: dict[str, Any] | None = None
    cur: LiveEncounter | None = None
    pending_after: list[LiveEncounter] = []  # ended encounters waiting for the next tick status
    for line in text.splitlines():
        m = _TICK.search(line)
        if m:
            last_tick = {"t": float(m.group(2)), "pos": (float(m.group(3)), float(m.group(4)), float(m.group(5))),
                         "move": m.group(6), "health": m.group(7)}
            for e in pending_after:
                e.end_pos = last_tick["pos"]
                e.move_status_after = last_tick["move"]
                e.stuck_after = last_tick["move"] == "stuck"
            pending_after = []
            continue
        m = _ENGAGE.search(line)
        if m:
            cur = LiveEncounter(index=len(encounters) + 1, hp_before=float(m.group(2)),
                                hp_after_hit=float(m.group(3)), hit_damage=float(m.group(1)),
                                interrupted=m.group(4))
            if last_tick:
                cur.start_pos = last_tick["pos"]
                cur.start_t = last_tick["t"]
            encounters.append(cur)
            continue
        if line.startswith("[wall]"):
            if cur is not None:
                cur.wall_events += 1
            elif encounters:
                encounters[-1].wall_events += 1
            continue
        if cur is None:
            continue
        m = _FIGHT.search(line)
        if m:
            cur.hp_samples.append(float(m.group(1)))
            continue
        m = _RETREAT.search(line)
        if m:
            cur.retreated = True
            cur.retreat_hp = float(m.group(1) or m.group(2))
            continue
        m = _END.search(line)
        if m:
            cur.end_reason = m.group(1)
            cur.outcome = m.group(2)
            cur.hp_lost = float(m.group(3))
            cur.swings = int(m.group(4))
            pending_after.append(cur)
            cur = None
    return encounters


def summarize_live_encounters(encs: list[LiveEncounter]) -> dict[str, Any]:
    if not encs:
        return {"encounters": 0}
    hits = [round(e.hit_damage, 1) for e in encs]
    return {
        "encounters": len(encs),
        "hp_trace": [e.hp_before for e in encs] + [encs[-1].hp_after_hit],
        "hit_damages": hits,
        "median_hit_damage": sorted(hits)[len(hits) // 2],
        "outcomes": [e.outcome for e in encs],
        "retreated": sum(1 for e in encs if e.retreated or e.outcome == "retreated"),
        "fought_off": sum(1 for e in encs if e.outcome == "fought_off"),
        "wall_events": sum(e.wall_events for e in encs),
        "stuck_after_retreat": any(e.stuck_after for e in encs),
        "lowest_hp": min(e.hp_after_hit for e in encs),
    }


# =====================================================================================
# Scenarios
# =====================================================================================


@dataclass
class Wall:
    """Blocking wall / cliff edge as a thick segment from (ax, ay) to (bx, by), rotatable with the scene.
    ``blocks_los`` controls Hog aggro breaks."""
    ax: float
    ay: float
    bx: float
    by: float
    thickness: float = 300.0
    blocks_los: bool = True


@dataclass
class Spawn:
    creature: str
    x: float
    y: float
    delay_s: float = 0.0
    persistent: bool = False


@dataclass
class Scenario:
    name: str
    spawns: list[Spawn]
    pioneer_hp: float = 100.0
    pioneer_yaw: float = 0.0
    walls: list[Wall] = field(default_factory=list)
    duration_s: float = 90.0
    expose_creatures: bool = False     # False = live situation: /api/state has no creature list
    live_replay: bool = False
    source: str = "roster"
    notes: str = ""
    enemy_type: str = ""               # primary enemy family for per-enemy breakdown
    distance_band: str = ""             # close | medium | long (distance sweep)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def roster_scenarios() -> list[Scenario]:
    return [
        Scenario("hog_open_field", [Spawn("fluffy_tailed_hog", 1500, 300)], notes="single Hog, open ground"),
        Scenario("two_hogs_open_field", [Spawn("fluffy_tailed_hog", 1400, 400), Spawn("fluffy_tailed_hog", -900, 1300)],
                 notes="multi-attacker: two Hogs"),
        Scenario("hog_wall_behind", [Spawn("fluffy_tailed_hog", 1500, 0)], pioneer_hp=30.0,
                 walls=[Wall(-750, -3000, -750, 3000)],
                 notes="wall/cliff right behind the pioneer: retreat straight back gets stuck"),
        Scenario("alpha_hog", [Spawn("alpha_hog", 1600, 200)], notes="Alpha Hog: 60 HP, retreat until reset"),
        Scenario("plasma_spitter", [Spawn("plasma_spitter_forest", 2200, 0)], notes="predictive ranged attacker"),
        Scenario("crab_hatcher", [Spawn("flying_crab_hatcher", 700, 200)], notes="hatcher releases flying crabs"),
        Scenario("baby_stingers", [Spawn("baby_stinger", 1200, 300), Spawn("baby_stinger", -800, -1000, delay_s=3.0)],
                 notes="two Baby Stingers"),
    ]


# Starting-distance sweep (cm from the pioneer) for each enemy family.
DISTANCE_BANDS: dict[str, float] = {"close": 600.0, "medium": 1500.0, "long": 2800.0}

SWEEP_ENEMIES: dict[str, str] = {
    "fluffy_tailed_hog": "Fluffy-tailed Hog",
    "alpha_hog": "Alpha Hog",
    "plasma_spitter_forest": "Plasma Spitter",
    "flying_crab_hatcher": "Crab Hatcher",
    "baby_stinger": "Baby Stinger",
}


def enemy_family(creature_key: str) -> str:
    st = CREATURES.get(creature_key)
    name = st.name if st else creature_key
    low = (creature_key + " " + name).lower()
    if "alpha" in low and "hog" in low:
        return "Alpha Hog"
    if "hog" in low:
        return "Fluffy-tailed Hog"
    if "spitter" in low:
        return "Plasma Spitter"
    if "hatcher" in low or "crab" in low:
        return "Crab Hatcher"
    if "stinger" in low:
        return "Stinger"
    return name


def tag_scenarios(scenarios: list[Scenario]) -> list[Scenario]:
    for s in scenarios:
        if not s.enemy_type and s.spawns:
            fams = []
            for sp in s.spawns:
                f = enemy_family(sp.creature)
                if f not in fams:
                    fams.append(f)
            s.enemy_type = " + ".join(fams) + (" (live replay)" if s.live_replay else "")
            if len(s.spawns) > 1 and not s.live_replay:
                s.enemy_type += " x%d" % len(s.spawns) if len(set(sp.creature for sp in s.spawns)) == 1 else ""
    return scenarios


def _template_for_class(class_name: str) -> str | None:
    """Map a discovered creature class (e.g. Char_Hog_C, BP_Spitter_C) onto a sandbox template."""
    low = class_name.lower()
    if "hog" in low:
        return "alpha_hog" if ("alpha" in low or "big" in low) else "fluffy_tailed_hog"
    if "spitter" in low:
        return "plasma_spitter_forest"
    if "hatcher" in low:
        return "flying_crab_hatcher"
    if "crab" in low:
        return "flying_crab"
    if "stinger" in low:
        return "alpha_stinger" if ("alpha" in low or "big" in low) else "baby_stinger"
    return None


def load_roster_json(path: Path) -> tuple[dict[str, str], list[str]]:
    """Read a custom creature roster JSON. Returns ({template_key: label}, [unmapped class names]).

    Accepts agent_state/creature_roster.json ({"classes": [{"class_name": ...}]}), a list of names,
    a list of objects, or {"creatures": {key: stats-dict}} with custom CreatureStats overrides.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    names: list[str] = []
    custom: dict[str, dict[str, Any]] = {}
    if isinstance(data, dict) and isinstance(data.get("classes"), list):
        items = data["classes"]
    elif isinstance(data, dict) and isinstance(data.get("creatures"), (list, dict)):
        items = data["creatures"]
    elif isinstance(data, list):
        items = data
    else:
        items = []
    if isinstance(items, dict):
        for k, v in items.items():
            if isinstance(v, dict):
                custom[str(k)] = v
            else:
                names.append(str(k))
    else:
        for it in items:
            if isinstance(it, str):
                names.append(it)
            elif isinstance(it, dict):
                n = it.get("class_name") or it.get("name") or it.get("type")
                if n:
                    names.append(str(n))
                if isinstance(it.get("stats"), dict) and n:
                    custom[str(n)] = it["stats"]
    out: dict[str, str] = {}
    unmapped: list[str] = []
    valid = {f.name for f in __import__("dataclasses").fields(CreatureStats)}
    for key, stats in custom.items():
        base_key = _template_for_class(key) or "fluffy_tailed_hog"
        base = CREATURES[base_key]
        clean = {k: v for k, v in stats.items() if k in valid and k != "name"}
        new_key = "custom_" + "".join(ch if ch.isalnum() else "_" for ch in key.lower())
        try:
            CREATURES[new_key] = replace_stats(base, name=str(stats.get("name") or key), **clean)
            out[new_key] = str(stats.get("name") or key)
        except TypeError:
            unmapped.append(key)
    for n in names:
        t = _template_for_class(n)
        if t is None:
            unmapped.append(n)
        elif t not in out:
            out[t] = SWEEP_ENEMIES.get(t, CREATURES[t].name)
    return out, unmapped


def replace_stats(base: CreatureStats, **changes: Any) -> CreatureStats:
    from dataclasses import replace as _r
    return _r(base, **changes)


def sweep_scenarios(enemies: dict[str, str] | None = None,
                    bands: dict[str, float] | None = None) -> list[Scenario]:
    """One scenario per enemy family per starting-distance band (close / medium / long)."""
    enemies = enemies or SWEEP_ENEMIES
    bands = bands or DISTANCE_BANDS
    out = []
    for key, label in enemies.items():
        for band, dist in bands.items():
            count = 2 if key == "baby_stinger" else 1
            spawns = [Spawn(key, dist, 150.0)]
            if count == 2:
                spawns.append(Spawn(key, -dist * 0.8, -dist * 0.6, delay_s=2.0))
            out.append(Scenario(f"sweep_{key}_{band}", spawns, source="sweep", enemy_type=label,
                                distance_band=band,
                                notes=f"{label} starting {dist:.0f} cm away ({band})"))
    return out


def bridge_scenarios(scenarios: list[Scenario]) -> list[Scenario]:
    """Copies of scenarios as they look once the SML creature bridge (5e05395) is loaded: /api/state
    exposes nearby_creatures / hostiles, so ThreatScout and the preemptive tactic can see enemies
    before the first hit. Originals (no creature list) are kept unchanged."""
    out = []
    for sc in scenarios:
        d = sc.to_dict()
        d["spawns"] = [Spawn(**sp) for sp in d["spawns"]]
        d["walls"] = [Wall(**w) for w in d["walls"]]
        d["name"] = "bridge_" + sc.name
        d["expose_creatures"] = True
        d["enemy_type"] = (sc.enemy_type or "")
        d["notes"] = (sc.notes + "; " if sc.notes else "") + "creature bridge loaded (hostiles exposed)"
        out.append(Scenario(**d))
    return out


def live_replay_scenarios(encs: list[LiveEncounter], summary: dict[str, Any] | None = None) -> list[Scenario]:
    """Turn parsed live encounters into repeatable headless scenarios.

    The live log shows ~10 HP per hit (Hog charge damage), the first two fights 'fought_off', then a
    persistent chaser re-engaging during retreats (HP 31 -> 22 -> 12 -> 15 -> 20 -> 6), wall/cliff
    detours, and finally move=stuck at the retreat spot. Creature types are inferred from damage.
    """
    if not encs:
        return []
    summary = summary or summarize_live_encounters(encs)
    hit = float(summary.get("median_hit_damage") or 10.0)
    hog = "fluffy_tailed_hog" if hit <= 12.0 else "alpha_hog"
    out: list[Scenario] = []
    first = encs[0]
    out.append(Scenario("live_first_fight", [Spawn(hog, 1200, 250)], pioneer_hp=first.hp_before,
                        live_replay=True, source="live-log",
                        notes=f"live encounter #1: HP {first.hp_before:.0f} -> outcome {first.outcome}"))
    if len(encs) >= 2:
        out.append(Scenario("live_two_attackers",
                            [Spawn(hog, 1300, 300), Spawn(hog, -1100, 900, delay_s=8.0, persistent=True)],
                            pioneer_hp=first.hp_before, live_replay=True, source="live-log",
                            notes="live: fought off one attacker, then attacked again right after"))
    retreat_chain = [e for e in encs if e.retreated or e.outcome == "retreated"]
    if retreat_chain:
        hp0 = retreat_chain[0].hp_before
        out.append(Scenario("live_chase_during_retreat", [Spawn(hog, 900, -200, persistent=True)],
                            pioneer_hp=hp0, live_replay=True, source="live-log",
                            notes=f"live retreat chain from HP {hp0:.0f}, chased between retreats"))
    if any(e.wall_events for e in encs) or summary.get("stuck_after_retreat"):
        later = [e for e in retreat_chain if e.wall_events] or retreat_chain
        hp0 = min(e.hp_before for e in later) if later else encs[-1].hp_before
        out.append(Scenario("live_wall_trap_retreat", [Spawn(hog, 1000, 150, persistent=True)],
                            pioneer_hp=hp0, pioneer_yaw=180.0,
                            walls=[Wall(-850, -3500, -850, 3500)],
                            live_replay=True, source="live-log",
                            notes="live: retreat ran into wall/cliff detours and ended move=stuck"))
    out.append(Scenario("live_full_gauntlet",
                        [Spawn(hog, 1300, 300), Spawn(hog, -1200, 800, delay_s=14.0, persistent=True)],
                        pioneer_hp=first.hp_before, walls=[Wall(-2450, -3500, -2450, 3500)],
                        duration_s=120.0, live_replay=True, source="live-log",
                        notes="live sequence: two fights, persistent chaser, wall on the retreat side"))
    return out


# =====================================================================================
# Headless client shim + world simulation
# =====================================================================================


@dataclass
class Creature:
    stats: CreatureStats
    x: float
    y: float
    cid: int
    hp: float = 0.0
    alive: bool = True
    aggro: float = 0.0
    fighting: bool = False
    state: str = "idle"          # idle | chase | windup | charge | recover | cooldown | return
    state_t: float = 0.0
    charge_dir: tuple[float, float] = (0.0, 0.0)
    charge_hit: bool = False
    cooldown_t: float = 0.0
    unseen_low_s: float = 0.0
    stun_t: float = 0.0
    stun_cd_t: float = 0.0
    stun_build: int = 0
    last_stun_hit_t: float = -99.0
    home: tuple[float, float] = (0.0, 0.0)
    persistent: bool = False
    spawned_children: bool = False

    def __post_init__(self) -> None:
        self.hp = self.stats.hp
        self.home = (self.x, self.y)


class SandboxClient:
    """Headless stand-in for PioneerClient: applies Defender commands to the simulated world."""

    def __init__(self, world: "CombatWorld") -> None:
        self.world = world
        self.keys: list[tuple[str, str]] = []

    def _request(self, method: str, path: str, json: dict[str, Any] | None = None,
                 params: dict[str, Any] | None = None) -> dict[str, Any]:
        if path == "/api/input/key":
            body = json or {}
            self.world.on_key(str(body.get("key")), str(body.get("action", "tap")), body.get("hold_ms"))
            self.keys.append((str(body.get("key")), str(body.get("action", "tap"))))
        elif path == "/api/physical/equip_hand":
            # hand-slot hook: puts the requested hand equipment (Xeno-Zapper) in hand
            item = str((json or {}).get("item", ""))
            if "zapper" in item.lower():
                self.world.equipped = True
                return {"ok": True, "equipped": item, "confirmed_in_hand": True}
            return {"ok": False, "status_code": 409, "reason": "item_not_hand_equipment"}
        return {"ok": True}

    def autopilot(self, action: str = "status", **kw: Any) -> dict[str, Any]:
        if action == "cancel":
            self.world.move_target = None
        return {"ok": True}

    def move(self, x: float, y: float, z: float, acceptance_radius: float = 200.0) -> dict[str, Any]:
        self.world.move_target = (float(x), float(y), float(acceptance_radius))
        return {"ok": True}

    def look(self, x: float | None = None, y: float | None = None, z: float | None = None,
             target_id: str | None = None, duration: float = 1.5) -> dict[str, Any]:
        if x is not None and y is not None:
            self.world.yaw = math.degrees(math.atan2(float(y) - self.world.py, float(x) - self.world.px))
        return {"ok": True}


def _point_segment_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0.0 if L < 1e-9 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _segments_intersect(p1, p2, p3, p4) -> bool:
    def orient(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    d1, d2 = orient(p3, p4, p1), orient(p3, p4, p2)
    d3, d4 = orient(p1, p2, p3), orient(p1, p2, p4)
    return ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0))


def _segment_hits_wall(ax: float, ay: float, bx: float, by: float, w: Wall) -> bool:
    if _segments_intersect((ax, ay), (bx, by), (w.ax, w.ay), (w.bx, w.by)):
        return True
    half = w.thickness / 2.0
    return min(_point_segment_dist(ax, ay, w.ax, w.ay, w.bx, w.by),
               _point_segment_dist(bx, by, w.ax, w.ay, w.bx, w.by)) <= half


class CombatWorld:
    def __init__(self, scenario: Scenario, seed: int = 0) -> None:
        self.sc = scenario
        self.rng = random.Random(seed)
        self.t = 0.0
        self.px, self.py = 0.0, 0.0
        self.yaw = scenario.pioneer_yaw
        self.hp = scenario.pioneer_hp
        self.max_hp = PIONEER.max_hp
        self.dead = False
        self.last_damage_t = -99.0
        self.damage_taken = 0.0
        self.air_until = -1.0
        self.vx = 0.0
        self.vy = 0.0
        self.kb: tuple[float, float, float] | None = None
        self.move_target: tuple[float, float, float] | None = None
        self.equipped = False
        self.pending_swings: list[float] = []
        self.last_swing_t = -99.0
        self.strafe: tuple[str, float] | None = None
        self.walls = list(scenario.walls)
        self.creatures: list[Creature] = []
        self.pending_spawns: list[Spawn] = list(scenario.spawns)
        self._spawn_due()
        self.kills = 0
        self.hits_landed = 0
        self.swings = 0
        self.stuck_s = 0.0

    # ------------------------------------------------------------------ geometry
    def blocked(self, x: float, y: float) -> bool:
        r = PIONEER.body_radius_cm
        return any(_point_segment_dist(x, y, w.ax, w.ay, w.bx, w.by) <= w.thickness / 2.0 + r for w in self.walls)

    def los(self, ax: float, ay: float, bx: float, by: float) -> bool:
        return not any(w.blocks_los and _segment_hits_wall(ax, ay, bx, by, w) for w in self.walls)

    def _move_pioneer(self, dx: float, dy: float) -> float:
        dist = math.hypot(dx, dy)
        if dist > 25.0 and self.walls:  # sub-step so fast moves (knockback) cannot tunnel through walls
            n = int(dist // 25.0) + 1
            return sum(self._move_pioneer(dx / n, dy / n) for _ in range(n))
        nx, ny = self.px + dx, self.py + dy
        if not self.blocked(nx, ny):
            self.px, self.py = nx, ny
            return math.hypot(dx, dy)
        if not self.blocked(nx, self.py):
            self.px = nx
            return abs(dx)
        if not self.blocked(self.px, ny):
            self.py = ny
            return abs(dy)
        return 0.0

    # ------------------------------------------------------------------ inputs
    def on_key(self, key: str, action: str, hold_ms: Any) -> None:
        if action == "release":
            if key in ("A", "D") and self.strafe and self.strafe[0] == key:
                self.strafe = None
            return
        if key == "1":
            self.equipped = True
        elif key == "H":
            self.equipped = not self.equipped  # holster toggle (H unholsters when holstered)
        elif key == "LeftMouseButton":
            if self.equipped:
                self._schedule_swing()
        elif key in ("A", "D"):
            self.strafe = (key, self.t + (float(hold_ms) if hold_ms else 200.0) / 1000.0)
        elif key == "Space":
            self.air_until = self.t + PIONEER.jump_air_s

    def _schedule_swing(self) -> None:
        if self.pending_swings:
            at = max(self.pending_swings) + ZAPPER.swing_interval_s
        elif -90 < self.last_swing_t and self.t - self.last_swing_t < ZAPPER.first_swing_recovery_s:
            at = self.last_swing_t + ZAPPER.first_swing_recovery_s
        else:
            at = self.t
        self.pending_swings.append(at)

    def _do_swing(self) -> None:
        self.swings += 1
        self.last_swing_t = self.t
        best, best_d = None, float("inf")
        for c in self.creatures:
            if not c.alive:
                continue
            d = math.hypot(c.x - self.px, c.y - self.py)
            if d > ZAPPER.reach_cm + 60.0:
                continue
            ang = math.degrees(math.atan2(c.y - self.py, c.x - self.px)) - self.yaw
            ang = (ang + 180.0) % 360.0 - 180.0
            if abs(ang) <= ZAPPER.cone_half_deg and d < best_d:
                best, best_d = c, d
        if best is None:
            return
        self.hits_landed += 1
        best.hp -= ZAPPER.damage
        if best.state == "charge":
            best.state, best.state_t = "recover", 0.0  # hitting a charging Hog stops its run
        if best.stats.can_be_stunned and self.t >= best.stun_cd_t:
            best.stun_build = best.stun_build + 1 if self.t - best.last_stun_hit_t <= 1.0 else 1
            best.last_stun_hit_t = self.t
            if best.stun_build >= best.stats.stun_hits:
                best.stun_t = best.stats.stun_duration_s
                best.stun_cd_t = self.t + best.stats.stun_cooldown_s
                best.stun_build = 0
        if best.hp <= 0:
            best.alive = False
            best.fighting = False
            self.kills += 1

    # ------------------------------------------------------------------ damage / regen
    def hurt(self, dmg: float, from_x: float, from_y: float, knockback: float = 0.0) -> None:
        if self.dead or dmg <= 0:
            return
        self.hp -= dmg
        self.damage_taken += dmg
        self.last_damage_t = self.t
        if knockback > 0:
            dx, dy = self.px - from_x, self.py - from_y
            n = math.hypot(dx, dy) or 1.0
            self.kb = (dx / n * knockback, dy / n * knockback, 0.3)
        if self.hp <= 0:
            self.hp = 0.0
            self.dead = True

    def _regen(self, dt: float) -> None:
        if self.dead or self.t - self.last_damage_t < PIONEER.regen_delay_s:
            return
        if self.hp < PIONEER.regen_fast_cap:
            self.hp = min(PIONEER.regen_fast_cap, self.hp + PIONEER.regen_fast_hp_s * dt)
        elif self.hp < self.max_hp:
            self.hp = min(self.max_hp, self.hp + PIONEER.regen_slow_hp_s * dt)

    # ------------------------------------------------------------------ creatures
    def _spawn_due(self) -> None:
        still = []
        for s in self.pending_spawns:
            if s.delay_s <= self.t + 1e-9:
                self.creatures.append(Creature(stats=CREATURES[s.creature], x=s.x, y=s.y,
                                               cid=len(self.creatures) + 1, persistent=s.persistent))
            else:
                still.append(s)
        self.pending_spawns = still

    def _step_toward(self, c: Creature, tx: float, ty: float, speed: float, dt: float) -> None:
        dx, dy = tx - c.x, ty - c.y
        n = math.hypot(dx, dy)
        if n < 1e-6:
            return
        step = min(n, speed * dt)
        nx, ny = c.x + dx / n * step, c.y + dy / n * step
        if not self.blocked(nx, ny):
            c.x, c.y = nx, ny
        elif not self.blocked(nx, c.y):
            c.x = nx
        elif not self.blocked(c.x, ny):
            c.y = ny

    def _creature_step(self, c: Creature, dt: float) -> None:
        if not c.alive:
            return
        st = c.stats
        if c.stun_t > 0:
            c.stun_t -= dt
            return
        d = math.hypot(self.px - c.x, self.py - c.y)
        visible = self.los(c.x, c.y, self.px, self.py)
        if st.style == "hatcher":
            if not c.spawned_children and d <= st.aggro_range_cm:
                c.spawned_children = True
                c.fighting = True
                for _ in range(3):
                    ang = self.rng.uniform(0, 2 * math.pi)
                    self.creatures.append(Creature(stats=CREATURES["flying_crab"], x=c.x + math.cos(ang) * 150,
                                                   y=c.y + math.sin(ang) * 150, cid=len(self.creatures) + 1,
                                                   persistent=c.persistent))
            return
        sees = visible and d <= st.aggro_range_cm
        if sees and d <= AGGRO.instant_see_cm:
            c.aggro = AGGRO.meter_max
        elif sees:
            c.aggro = min(AGGRO.meter_max, c.aggro + AGGRO.gain_per_s_visible * dt)
        elif not visible:
            c.aggro = max(0.0, c.aggro - AGGRO.decay_per_s_when_unseen * dt)
        if c.persistent and not self.dead:
            c.aggro = max(c.aggro, AGGRO.fight_threshold + 5.0)
        if not c.fighting and c.aggro >= AGGRO.fight_threshold and not self.dead:
            c.fighting = True
            c.state = "chase"
        if c.fighting:
            if c.aggro < AGGRO.fight_threshold * 0.5 and not c.persistent:
                c.unseen_low_s += dt
                if c.unseen_low_s >= AGGRO.lose_interest_after_s or (
                        st.breaks_aggro_on_los_loss and not visible and c.unseen_low_s > 3.0):
                    c.fighting = False
                    c.state = "idle"
            else:
                c.unseen_low_s = 0.0
            if math.hypot(c.x - c.home[0], c.y - c.home[1]) > st.leash_cm and not c.persistent:
                c.fighting = False
                c.state = "return"
        if self.dead:
            c.fighting = False  # keeps loitering at the corpse location in game; irrelevant to survival
        if not c.fighting:
            if c.state == "return":
                self._step_toward(c, c.home[0], c.home[1], st.speed_cm_s * 0.6, dt)
            return
        if st.style == "charge":
            self._charge_ai(c, d, dt)
        elif st.style == "ranged":
            self._ranged_ai(c, d, dt)
        elif st.style == "dive":
            self._dive_ai(c, d, dt)
        else:
            self._melee_ai(c, d, dt)

    def _charge_ai(self, c: Creature, d: float, dt: float) -> None:
        st = c.stats
        c.state_t += dt
        if c.state in ("chase", "idle", "return"):
            c.state = "chase"
            if d <= st.charge_trigger_cm and c.cooldown_t <= 0 and self.los(c.x, c.y, self.px, self.py):
                c.state, c.state_t = "windup", 0.0
            elif d > st.attack_range_cm * 0.8:
                self._step_toward(c, self.px, self.py, st.speed_cm_s, dt)
            c.cooldown_t = max(0.0, c.cooldown_t - dt)
        elif c.state == "windup":
            if c.state_t >= 0.6:
                dx, dy = self.px - c.x, self.py - c.y
                n = math.hypot(dx, dy) or 1.0
                c.charge_dir = (dx / n, dy / n)
                c.state, c.state_t, c.charge_hit = "charge", 0.0, False
        elif c.state == "charge":
            step = st.charge_speed_cm_s * dt
            nx, ny = c.x + c.charge_dir[0] * step, c.y + c.charge_dir[1] * step
            if self.blocked(nx, ny):
                c.state, c.state_t = "recover", 0.0
            else:
                c.x, c.y = nx, ny
            if c.state == "charge" and not c.charge_hit and math.hypot(self.px - c.x, self.py - c.y) <= st.attack_range_cm:
                c.charge_hit = True
                if self.t >= self.air_until:  # airborne = jumped over the charge
                    self.hurt(st.damage, c.x - c.charge_dir[0] * 50, c.y - c.charge_dir[1] * 50, st.knockback_cm)
                c.state, c.state_t = "recover", 0.0
            if c.state == "charge" and c.state_t >= 1.2:
                c.state, c.state_t = "recover", 0.0
        elif c.state == "recover":
            if c.state_t >= st.action_recovery_s:
                if st.alt_damage > 0 and math.hypot(self.px - c.x, self.py - c.y) <= st.attack_range_cm + 60:
                    self.hurt(st.alt_damage, c.x, c.y)
                c.state, c.state_t = "cooldown", 0.0
                c.cooldown_t = st.action_cooldown_s * self.rng.uniform(0.6, 0.9)
        elif c.state == "cooldown":
            c.cooldown_t -= dt
            if d > st.attack_range_cm:
                self._step_toward(c, self.px, self.py, st.speed_cm_s, dt)
            if c.cooldown_t <= 0:
                c.state = "chase"

    def _ranged_ai(self, c: Creature, d: float, dt: float) -> None:
        st = c.stats
        c.cooldown_t -= dt
        if d < 900:
            self._step_toward(c, c.x - (self.px - c.x), c.y - (self.py - c.y), st.speed_cm_s, dt)
        elif d > 2000:
            self._step_toward(c, self.px, self.py, st.speed_cm_s, dt)
        if c.cooldown_t <= 0 and d <= st.attack_range_cm and self.los(c.x, c.y, self.px, self.py):
            c.cooldown_t = st.action_cooldown_s * 0.5
            flight = d / 1800.0
            ax, ay = (self.px + self.vx * flight, self.py + self.vy * flight) if st.predictive_aim else (self.px, self.py)
            miss = math.hypot(self.px - ax, self.py - ay)  # changing direction during flight dodges
            if self.rng.random() < 0.15:
                miss += 300.0
            if miss <= 160.0:
                if d < 900:
                    self.hurt(self.rng.uniform(1.0, st.damage), c.x, c.y, 900.0)
                else:
                    self.hurt(self.rng.uniform(1.0, st.alt_damage or st.damage), c.x, c.y)

    def _dive_ai(self, c: Creature, d: float, dt: float) -> None:
        st = c.stats
        c.cooldown_t -= dt
        self._step_toward(c, self.px, self.py, st.speed_cm_s, dt)
        if d <= 150 and c.cooldown_t <= 0:
            c.cooldown_t = 2.5
            if self.t >= self.air_until:
                self.hurt(st.damage, c.x, c.y)

    def _melee_ai(self, c: Creature, d: float, dt: float) -> None:
        st = c.stats
        c.cooldown_t -= dt
        if d > st.attack_range_cm * 0.8:
            leap = st.alt_damage > st.damage and d < 900
            self._step_toward(c, self.px, self.py, st.speed_cm_s * (1.8 if leap else 1.0), dt)
        if d <= st.attack_range_cm + 40 and c.cooldown_t <= 0:
            c.cooldown_t = st.action_cooldown_s * 0.4
            dmg = st.damage
            if st.alt_damage > st.damage and self.rng.random() < 0.3:
                dmg = st.alt_damage
            elif 0 < st.alt_damage < st.damage:
                dmg = self.rng.uniform(st.alt_damage, st.damage)
            self.hurt(dmg, c.x, c.y)

    # ------------------------------------------------------------------ step
    def step(self, dt: float) -> None:
        self.t += dt
        self._spawn_due()
        ox, oy = self.px, self.py
        due = [s for s in self.pending_swings if s <= self.t + 1e-9]
        self.pending_swings = [s for s in self.pending_swings if s > self.t + 1e-9]
        for _ in due:
            self._do_swing()
        if self.kb is not None:
            kx, ky, rem = self.kb
            self._move_pioneer(kx * dt, ky * dt)
            rem -= dt
            self.kb = (kx, ky, rem) if rem > 0 else None
        if self.strafe is not None:
            key, until = self.strafe
            if self.t <= until:
                side = -1.0 if key == "A" else 1.0
                ang = math.radians(self.yaw) + side * math.pi / 2
                self._move_pioneer(math.cos(ang) * PIONEER.strafe_speed_cm_s * dt,
                                   math.sin(ang) * PIONEER.strafe_speed_cm_s * dt)
            else:
                self.strafe = None
        if self.move_target is not None and self.kb is None:
            tx, ty, acc = self.move_target
            d = math.hypot(tx - self.px, ty - self.py)
            if d <= max(acc, 30.0):
                self.move_target = None
            else:
                step = min(d, PIONEER.run_speed_cm_s * dt)
                moved = self._move_pioneer((tx - self.px) / d * step, (ty - self.py) / d * step)
                if moved < step * 0.2:
                    self.stuck_s += dt
        for c in list(self.creatures):
            self._creature_step(c, dt)
        self.vx, self.vy = (self.px - ox) / dt, (self.py - oy) / dt
        self._regen(dt)

    def state(self) -> dict[str, Any]:
        s: dict[str, Any] = {
            "ok": True,
            "game_time_seconds": round(self.t, 3),
            "autopilot_paused": False,
            "is_mining": False,
            "movement": {"status": "moving" if self.move_target else "idle",
                         "has_target": self.move_target is not None},
            "pioneer": {
                "present": True,
                "position": {"x": self.px, "y": self.py, "z": 0.0},
                "rotation": {"pitch": 0.0, "yaw": self.yaw, "roll": 0.0},
                "health": round(self.hp, 3),
                "max_health": self.max_hp,
                "inventory": [],
            },
        }
        if self.sc.expose_creatures:
            s["hostiles"] = [
                {"id": f"c{c.cid}", "type": c.stats.name, "position": {"x": c.x, "y": c.y, "z": 0.0},
                 "health": c.hp, "alive": c.alive}
                for c in self.creatures if c.alive
            ]
        return s

    def threats_active(self) -> bool:
        if self.pending_spawns:
            return True
        return any(c.alive and c.fighting and c.stats.style != "hatcher" for c in self.creatures)


# =====================================================================================
# Episodes
# =====================================================================================


@dataclass
class EpisodeResult:
    scenario: str
    seed: int
    survived: bool
    won: bool
    hp_left: float
    damage_taken: float
    kills: int
    duration_s: float
    stuck_s: float
    outcome: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _rotate_scenario_geometry(world: CombatWorld, scenario: Scenario, rot: float, jr: random.Random) -> None:
    for c in world.creatures:
        r = math.hypot(c.x, c.y) * jr.uniform(0.9, 1.1)
        a = math.atan2(c.y, c.x) + rot + jr.uniform(-0.15, 0.15)
        c.x, c.y = math.cos(a) * r, math.sin(a) * r
        c.home = (c.x, c.y)
    world.pending_spawns = [
        Spawn(s.creature,
              s.x * math.cos(rot) - s.y * math.sin(rot), s.x * math.sin(rot) + s.y * math.cos(rot),
              s.delay_s, s.persistent)
        for s in world.pending_spawns]
    def rot_pt(x: float, y: float) -> tuple[float, float]:
        return x * math.cos(rot) - y * math.sin(rot), x * math.sin(rot) + y * math.cos(rot)
    walls = []
    for w in scenario.walls:
        (ax, ay), (bx, by) = rot_pt(w.ax, w.ay), rot_pt(w.bx, w.by)
        walls.append(Wall(ax, ay, bx, by, w.thickness, w.blocks_los))
    world.walls = walls
    world.yaw = (scenario.pioneer_yaw + math.degrees(rot)) % 360.0


def run_episode(scenario: Scenario, tactic: CombatTactic, seed: int = 0, verbose: bool = False) -> EpisodeResult:
    """Run one headless fight with the real DefenderAgent using ``tactic``. Deterministic in seed."""
    world = CombatWorld(scenario, seed=seed)
    jr = random.Random(seed * 7919 + 17)
    rot = jr.uniform(0, 2 * math.pi)
    _rotate_scenario_geometry(world, scenario, rot, jr)
    client = SandboxClient(world)
    defender = DefenderAgent(client=client, memory=SharedMemory(), tactic=tactic)  # type: ignore[arg-type]
    tick = PIONEER.tick_s
    next_tick = 0.0
    calm_since: float | None = None
    outcome = "timeout"
    sink = sys.stdout if verbose else io.StringIO()
    with contextlib.redirect_stdout(sink):
        while world.t < scenario.duration_s and not world.dead:
            if world.t + 1e-9 >= next_tick:
                next_tick += tick
                defender.combat_tick(world.state())
                # After combat ends, the live planner's HealthAgent "retreat" directive returns from the
                # tick without issuing any move, so a low-HP pioneer just stands where the retreat left it.
            world.step(DT)
            if not world.threats_active() and not defender.in_combat:
                calm_since = world.t if calm_since is None else calm_since
                if world.t - calm_since >= 8.0:
                    outcome = "cleared"
                    break
            else:
                calm_since = None
    if world.dead:
        outcome = "died"
    survived = not world.dead
    won = survived and outcome == "cleared"
    return EpisodeResult(scenario=scenario.name, seed=seed, survived=survived, won=won,
                         hp_left=round(world.hp, 2), damage_taken=round(world.damage_taken, 2),
                         kills=world.kills, duration_s=round(world.t, 2), stuck_s=round(world.stuck_s, 2),
                         outcome=outcome)


# =====================================================================================
# Tactics, tournament, promotion gate
# =====================================================================================


def candidate_tactics(base: CombatTactic = BASELINE_TACTIC) -> list[CombatTactic]:
    b = BASELINE_TACTIC
    cands = [
        b.with_changes("evasive_strafe_jump", strafe_hold_ms=600, jump_every_n_ticks=2),
        b.with_changes("early_retreat", critical_hp=35.0, retreat_hp=50.0),
        b.with_changes("long_retreat_fight_back", retreat_seconds=16.0, retreat_distance_cm=3500.0,
                       retreat_fight_back=True),
        b.with_changes("wall_aware_retreat", retreat_wall_avoid=True, retreat_seconds=14.0,
                       retreat_distance_cm=3000.0),
        b.with_changes("survivor", critical_hp=35.0, retreat_hp=50.0, retreat_seconds=16.0,
                       retreat_distance_cm=3500.0, retreat_wall_avoid=True, retreat_fight_back=True,
                       strafe_hold_ms=500, jump_every_n_ticks=2, calm_seconds=8.0, reengage_window_s=10.0),
        b.with_changes("survivor_angled_retreat", critical_hp=35.0, retreat_hp=50.0, retreat_seconds=16.0,
                       retreat_distance_cm=3500.0, retreat_wall_avoid=True, retreat_fight_back=True,
                       retreat_heading_offset_deg=60.0, strafe_hold_ms=500, jump_every_n_ticks=2,
                       calm_seconds=8.0, reengage_window_s=10.0),
        b.with_changes("stand_and_fight", critical_hp=12.0, retreat_hp=15.0, strafe_hold_ms=450,
                       jump_every_n_ticks=1),
    ]
    # Preemptive first strike (ThreatScout interrupt) on top of the baseline and on top of the
    # current best / promoted tactic, so it is benchmarked against both.
    cands.append(b.with_changes("preemptive_first_strike", preemptive=True))
    if base.name != BASELINE_TACTIC.name:
        cands.append(base.with_changes(f"preemptive_first_strike+{base.name}", preemptive=True))
        cands.append(base.with_changes(f"preemptive_no_alpha_evade+{base.name}", preemptive=True,
                                       preemptive_evade_alphas=False))
    else:
        cands.append(b.with_changes("preemptive_no_alpha_evade", preemptive=True, preemptive_evade_alphas=False))
    if base.name != BASELINE_TACTIC.name:
        cands.append(base)
    return cands


@dataclass
class GateConfig:
    min_survival_rate: float = 0.75
    min_survival_improvement: float = 0.02   # strictly better overall survival (or win rate if survival ties)
    max_scenario_regression: float = 0.10    # no scenario may drop more than this vs baseline


def _agg(results: list[EpisodeResult]) -> dict[str, Any]:
    n = max(1, len(results))
    by_sc: dict[str, list[EpisodeResult]] = {}
    for r in results:
        by_sc.setdefault(r.scenario, []).append(r)
    return {
        "episodes": len(results),
        "survival_rate": round(sum(r.survived for r in results) / n, 4),
        "win_rate": round(sum(r.won for r in results) / n, 4),
        "deaths": sum(1 for r in results if not r.survived),
        "avg_hp_left": round(sum(r.hp_left for r in results) / n, 2),
        "avg_damage_taken": round(sum(r.damage_taken for r in results) / n, 2),
        "avg_stuck_s": round(sum(r.stuck_s for r in results) / n, 2),
        "scenarios": {
            k: {"survival_rate": round(sum(r.survived for r in v) / len(v), 4),
                "win_rate": round(sum(r.won for r in v) / len(v), 4),
                "avg_hp_left": round(sum(r.hp_left for r in v) / len(v), 2),
                "deaths": sum(1 for r in v if not r.survived)}
            for k, v in by_sc.items()
        },
    }


_POOL: "cf.ProcessPoolExecutor | None" = None


def _episode_job(job: tuple[Scenario, CombatTactic, int]) -> EpisodeResult:
    sc, tactic, seed = job
    return run_episode(sc, tactic, seed=seed)


def resolve_workers(workers: str | int | None) -> int:
    if workers is None or str(workers).strip().lower() in ("auto", ""):
        return max(1, os.cpu_count() or 1)
    return max(1, int(workers))


def run_jobs(jobs: list[tuple[Scenario, CombatTactic, int]], workers: int = 1) -> list[EpisodeResult]:
    """Run episodes, optionally across worker processes. Results keep job order (deterministic)."""
    if workers <= 1 or len(jobs) <= 1:
        return [_episode_job(j) for j in jobs]
    pool = _POOL
    if pool is not None:
        return list(pool.map(_episode_job, jobs, chunksize=max(1, len(jobs) // (workers * 8))))
    with cf.ProcessPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(_episode_job, jobs, chunksize=max(1, len(jobs) // (workers * 8))))


def _breakdown(results: list[EpisodeResult], scenarios: list[Scenario], attr: str) -> dict[str, Any]:
    label = {s.name: (getattr(s, attr) or "unspecified") for s in scenarios}
    groups: dict[str, list[EpisodeResult]] = {}
    for r in results:
        groups.setdefault(label.get(r.scenario, "unspecified"), []).append(r)
    out = {}
    for k in sorted(groups):
        v = groups[k]
        out[k] = {"episodes": len(v),
                  "survival_rate": round(sum(r.survived for r in v) / len(v), 4),
                  "win_rate": round(sum(r.won for r in v) / len(v), 4),
                  "avg_hp_left": round(sum(r.hp_left for r in v) / len(v), 2),
                  "deaths": sum(1 for r in v if not r.survived)}
    return out


def evaluate_tactic(tactic: CombatTactic, scenarios: list[Scenario], episodes: int,
                    workers: int = 1) -> dict[str, Any]:
    jobs = [(sc, tactic, ep) for sc in scenarios for ep in range(episodes)]
    results = run_jobs(jobs, workers)
    agg = _agg(results)
    agg["tactic"] = tactic.name
    agg["params"] = tactic.params()
    agg["by_enemy"] = _breakdown(results, scenarios, "enemy_type")
    if any(s.distance_band for s in scenarios):
        agg["by_distance"] = _breakdown([r for r in results if any(
            s.name == r.scenario and s.distance_band for s in scenarios)], scenarios, "distance_band")
    return agg


def promotion_gate(baseline: dict[str, Any], candidate: dict[str, Any], live_names: Iterable[str],
                   gate: GateConfig = GateConfig()) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    bs, cs = baseline["survival_rate"], candidate["survival_rate"]
    bw, cw = baseline["win_rate"], candidate["win_rate"]
    if cs >= bs + gate.min_survival_improvement - 1e-9:
        better = True
    elif abs(cs - bs) < 1e-9 and cw > bw + 1e-9:
        better = True
    else:
        better = False
    if not better:
        reasons.append(f"not strictly better: survival {cs:.1%} vs baseline {bs:.1%}, win {cw:.1%} vs {bw:.1%}")
    if cs < gate.min_survival_rate:
        reasons.append(f"survival {cs:.1%} below safety target {gate.min_survival_rate:.0%}")
    live = set(live_names)
    for name, b in baseline["scenarios"].items():
        c = candidate["scenarios"].get(name)
        if not c:
            continue
        if name in live and c["survival_rate"] < b["survival_rate"] - 1e-9:
            reasons.append(f"regression on live replay '{name}': {c['survival_rate']:.1%} < {b['survival_rate']:.1%}")
        elif c["survival_rate"] < b["survival_rate"] - gate.max_scenario_regression - 1e-9:
            reasons.append(f"large regression on '{name}': {c['survival_rate']:.1%} < {b['survival_rate']:.1%}")
    return (not reasons), reasons


def _rank_key(r: dict[str, Any]) -> tuple:
    return (r["survival_rate"], r["win_rate"], r["avg_hp_left"])


def run_tournament(scenarios: list[Scenario], episodes: int = 12, baseline: CombatTactic = BASELINE_TACTIC,
                   candidates: list[CombatTactic] | None = None, gate: GateConfig = GateConfig(),
                   workers: int = 1) -> dict[str, Any]:
    global _POOL
    candidates = candidates if candidates is not None else candidate_tactics(baseline)
    scenarios = tag_scenarios(scenarios)
    live_names = [s.name for s in scenarios if s.live_replay]
    t0 = time.perf_counter()
    opened = False
    if workers > 1 and _POOL is None:
        try:
            _POOL = cf.ProcessPoolExecutor(max_workers=workers)
            opened = True
        except (OSError, PermissionError, NotImplementedError):
            _POOL = None
            workers = 1
    try:
        base_res = evaluate_tactic(baseline, scenarios, episodes, workers)
        results = [evaluate_tactic(c, scenarios, episodes, workers) for c in candidates if c.name != baseline.name]
    finally:
        if opened and _POOL is not None:
            _POOL.shutdown()
            _POOL = None
    sim_seconds = time.perf_counter() - t0
    ranked = sorted(results, key=_rank_key, reverse=True)
    decisions = []
    promoted: dict[str, Any] | None = None
    for r in ranked:
        ok, reasons = promotion_gate(base_res, r, live_names, gate)
        decisions.append({"tactic": r["tactic"], "passes_gate": ok,
                          "reasons": reasons or ["beats baseline and passes survival + live-replay gates"]})
        if ok and promoted is None:
            promoted = r
    return {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "episodes_per_scenario": episodes,
        "scenarios": [s.to_dict() for s in scenarios],
        "live_replay_scenarios": live_names,
        "gate": asdict(gate),
        "baseline": base_res,
        "candidates": ranked,
        "decisions": decisions,
        "promoted": promoted["tactic"] if promoted else None,
        "promoted_params": promoted["params"] if promoted else None,
        "workers": workers,
        "simulation_seconds": round(sim_seconds, 3),
        "enemy_breakdown": {r["tactic"]: r["by_enemy"] for r in [base_res] + ranked},
    }


def format_report(report: dict[str, Any]) -> str:
    lines = []
    b = report["baseline"]
    lines.append(f"Combat sandbox tournament: {len(report['scenarios'])} scenarios x "
                 f"{report['episodes_per_scenario']} episodes "
                 f"(live replays: {', '.join(report['live_replay_scenarios']) or 'none'})")
    lines.append(f"{'tactic':28s} {'survive':>8s} {'win':>8s} {'deaths':>7s} {'avgHP':>7s} {'avgDmg':>7s} {'stuck_s':>8s}")

    def row(r: dict[str, Any]) -> str:
        return (f"{r['tactic']:28s} {r['survival_rate']:8.1%} {r['win_rate']:8.1%} {r['deaths']:7d} "
                f"{r['avg_hp_left']:7.1f} {r['avg_damage_taken']:7.1f} {r['avg_stuck_s']:8.2f}")
    lines.append(row(b) + "  <- baseline")
    for r in report["candidates"]:
        lines.append(row(r))
    best_name = report["promoted"] or (report["candidates"][0]["tactic"] if report["candidates"] else None)
    best = next((c for c in report["candidates"] if c["tactic"] == best_name), None)
    if best:
        lines.append(f"Scenario survival / avg HP left (baseline -> {best['tactic']}):")
        for name in b["scenarios"]:
            bs, cs = b["scenarios"][name], best["scenarios"][name]
            tag = " [live replay]" if name in report["live_replay_scenarios"] else ""
            lines.append(f"  {name:28s} {bs['survival_rate']:7.1%} -> {cs['survival_rate']:7.1%}   "
                         f"HP {bs['avg_hp_left']:5.1f} -> {cs['avg_hp_left']:5.1f}{tag}")
    tactics_for_table = [b] + report["candidates"][:3]
    enemy_names = sorted({e for r in tactics_for_table for e in r.get("by_enemy", {})})
    if enemy_names:
        lines.append("Per-enemy survival / win (baseline vs top candidates):")
        lines.append("  " + f"{'enemy':34s}" + "".join(f"{r['tactic'][:22]:>24s}" for r in tactics_for_table))
        for e in enemy_names:
            row = "  " + f"{e:34s}"
            for r in tactics_for_table:
                cell = r.get("by_enemy", {}).get(e)
                row += f"{(format(cell['survival_rate'], '.0%') + ' / ' + format(cell['win_rate'], '.0%')) if cell else '-':>24s}"
            lines.append(row)
    dist_names = ["close", "medium", "long"]
    if any(r.get("by_distance") for r in tactics_for_table):
        lines.append("Starting-distance sweep survival / win (sweep scenarios only):")
        lines.append("  " + f"{'distance':34s}" + "".join(f"{r['tactic'][:22]:>24s}" for r in tactics_for_table))
        for dname in dist_names:
            row = "  " + f"{dname:34s}"
            for r in tactics_for_table:
                cell = (r.get("by_distance") or {}).get(dname)
                row += f"{(format(cell['survival_rate'], '.0%') + ' / ' + format(cell['win_rate'], '.0%')) if cell else '-':>24s}"
            lines.append(row)
    lines.append("Promotion gate:")
    for d in report["decisions"]:
        lines.append(f"  {d['tactic']:28s} {'PASS' if d['passes_gate'] else 'reject'}: {'; '.join(d['reasons'])}")
    if report["promoted"]:
        lines.append(f"Promoted: {report['promoted']}"
                     + (" (written to learned_profile.json)" if report.get("promotion_written")
                        else " (gate passed; profile not written, use --promote)"))
    else:
        lines.append("Promoted: none (baseline kept)")
    return "\n".join(lines)


# =====================================================================================
# Persistence + CLI
# =====================================================================================


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def save_history(report: dict[str, Any], path: Path, keep: int = 30) -> None:
    hist: list[Any] = []
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            hist = old.get("runs", []) if isinstance(old, dict) else []
        except (OSError, ValueError):
            hist = []
    hist.append(report)
    _atomic_write_json(path, {"runs": hist[-keep:]})


def promote_to_profile(report: dict[str, Any], profile_path: Path) -> bool:
    """Write the promoted tactic into learned_profile.json under 'combat_tactic' (other keys preserved)."""
    if not report.get("promoted"):
        return False
    data: dict[str, Any] = {}
    if profile_path.exists():
        try:
            loaded = json.loads(profile_path.read_text(encoding="utf-8"))
            data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            data = {}
    prev = data.get(PROFILE_KEY)
    win = next(c for c in report["candidates"] if c["tactic"] == report["promoted"])
    data[PROFILE_KEY] = {
        "name": report["promoted"],
        "params": report["promoted_params"],
        "promoted_at": report["at"],
        "source": "agent.combat_sandbox",
        "sandbox_survival_rate": win["survival_rate"],
        "sandbox_win_rate": win["win_rate"],
        "baseline_survival_rate": report["baseline"]["survival_rate"],
        "previous": prev.get("name") if isinstance(prev, dict) else None,
    }
    _atomic_write_json(profile_path, data)
    return True


def default_log_candidates() -> list[Path]:
    root = Path(__file__).resolve().parent.parent
    return [root.parent / "agent-v21-live.log", root / "agent_state" / "live_logs" / "agent-v21-live.log",
            root / "agent-v21-live.log"]


def build_scenarios(log_path: Path | None) -> tuple[list[Scenario], dict[str, Any], list[LiveEncounter]]:
    encs: list[LiveEncounter] = []
    if log_path and log_path.exists():
        encs = parse_live_log(log_path.read_text(encoding="utf-8", errors="replace"))
    summary = summarize_live_encounters(encs)
    return roster_scenarios() + live_replay_scenarios(encs, summary), summary, encs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Headless Satisfactory combat sandbox tournament")
    ap.add_argument("--log", type=str, default=None, help="live agent log to mine encounters from")
    ap.add_argument("--episodes", type=int, default=12, help="episodes per scenario per tactic")
    ap.add_argument("--promote", action="store_true", help="write the winner into learned_profile.json if gated")
    ap.add_argument("--profile", type=str, default=None, help="learned_profile.json path")
    ap.add_argument("--history", type=str, default=None, help="combat_sandbox_history.json path")
    ap.add_argument("--min-survival", type=float, default=GateConfig.min_survival_rate)
    ap.add_argument("--save-scenarios", type=str, default=None, help="write extracted scenarios JSON here")
    ap.add_argument("--json", action="store_true", help="print the full JSON report")
    ap.add_argument("--workers", default="1",
                    help="worker processes: 1 = sequential (default, deterministic tests), auto = CPU count, or N")
    ap.add_argument("--sweep", action="store_true",
                    help="add enemy-type x starting-distance (close/medium/long) sweep scenarios")
    ap.add_argument("--roster", type=str, default=None,
                    help="custom creature roster JSON (e.g. agent_state/creature_roster.json) for the sweep")
    ap.add_argument("--bridge", action="store_true",
                    help="also add copies of every scenario with the creature bridge loaded (hostiles exposed)")
    ap.add_argument("--benchmark", action="store_true",
                    help="also time the same tournament with --workers 1 and report the speedup")
    args = ap.parse_args(argv)

    log_path = Path(args.log) if args.log else next((p for p in default_log_candidates() if p.exists()), None)
    scenarios, summary, encs = build_scenarios(log_path)
    roster_note = ""
    if args.sweep or args.roster:
        enemies = dict(SWEEP_ENEMIES)
        if args.roster:
            extra, unmapped = load_roster_json(Path(args.roster))
            enemies.update(extra)
            roster_note = f"roster {args.roster}: {len(extra)} mapped" + (
                f", unmapped (no sandbox template): {', '.join(unmapped)}" if unmapped else "")
        scenarios = scenarios + sweep_scenarios(enemies)
    if args.bridge:
        scenarios = scenarios + bridge_scenarios(scenarios)
    workers = resolve_workers(args.workers)
    profile_path = Path(args.profile) if args.profile else default_profile_path()
    history_path = Path(args.history) if args.history else profile_path.parent / "combat_sandbox_history.json"
    current, note = load_promoted_tactic(profile_path)

    t0 = time.time()
    report = run_tournament(scenarios, episodes=args.episodes, baseline=current,
                            gate=GateConfig(min_survival_rate=args.min_survival), workers=workers)
    if args.benchmark and workers > 1:
        t_seq = time.perf_counter()
        run_tournament(scenarios, episodes=args.episodes, baseline=current,
                       gate=GateConfig(min_survival_rate=args.min_survival), workers=1)
        seq = time.perf_counter() - t_seq
        report["sequential_seconds"] = round(seq, 3)
        report["speedup_vs_sequential"] = round(seq / max(report["simulation_seconds"], 1e-6), 2)
    report["elapsed_s"] = round(time.time() - t0, 2)
    report["live_log"] = str(log_path) if log_path else None
    report["live_encounters"] = [e.to_dict() for e in encs]
    report["live_summary"] = summary
    report["baseline_source"] = note
    written = False
    if args.promote and report["promoted"]:
        written = promote_to_profile(report, profile_path)
    report["promotion_written"] = written
    save_history(report, history_path)
    if args.save_scenarios:
        _atomic_write_json(Path(args.save_scenarios), {"live_summary": summary,
                                                       "live_encounters": [e.to_dict() for e in encs],
                                                       "scenarios": [s.to_dict() for s in scenarios]})
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Live log: {log_path or 'none found'} | live encounters parsed: {summary.get('encounters', 0)}")
        if encs:
            print(f"Live HP trace: {' -> '.join(f'{h:.0f}' for h in summary['hp_trace'])} | hit damage ~"
                  f"{summary['median_hit_damage']} | outcomes {summary['outcomes']} | wall events "
                  f"{summary['wall_events']} | stuck after retreat: {summary['stuck_after_retreat']}")
        print(f"Baseline tactic: {current.name} ({note})")
        print(format_report(report))
        if roster_note:
            print(roster_note)
        speed = ""
        if "speedup_vs_sequential" in report:
            speed = (f" | sequential {report['sequential_seconds']}s"
                     f" | speedup {report['speedup_vs_sequential']}x")
        print(f"Workers: {report['workers']} | simulation {report['simulation_seconds']}s{speed}")
        print(f"History saved: {history_path} | elapsed {report['elapsed_s']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
