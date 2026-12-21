"""DefenderAgent: monitors nearby hostiles, equips/uses Xeno-Zapper, and routes around danger zones."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from agent.client import PioneerClient
from agent.combat_tactic import BASELINE_TACTIC, CombatTactic, load_promoted_tactic
from agent.shared_memory import SharedMemory, ThreatZone
from agent.threat_scout import ThreatScout, creature_label, is_high_threat


@dataclass
class DefenseAction:
    action: str  # "none" | "engage_xeno_zapper" | "retreat" | "detour"
    threat_id: str | None = None
    waypoint: dict[str, float] | None = None
    reason: str = ""


@dataclass
class DefenderAgent:
    client: PioneerClient
    memory: SharedMemory
    engage_range_cm: float = 650.0
    retreat_hp_ratio: float = 0.35
    retreat_distance_cm: float = 1600.0
    threat_log: list[str] = field(default_factory=list)
    combat: "CombatController | None" = None
    # Sandbox-promoted combat tactic; None = load from learned_profile.json ("combat_tactic"), else baseline.
    tactic: CombatTactic | None = None
    tactic_profile_path: str | None = None
    tactic_note: str = ""

    def __post_init__(self) -> None:
        if self.tactic is None:
            try:
                self.tactic, self.tactic_note = load_promoted_tactic(self.tactic_profile_path)
            except Exception as exc:  # never let a profile problem break combat
                self.tactic, self.tactic_note = BASELINE_TACTIC, f"tactic load failed ({exc!r}); baseline"

    def combat_tick(self, state: dict[str, Any], mining_hint: bool = False) -> "CombatResult":
        """Physical combat tick: returns whether combat owns this planner tick."""
        if self.combat is None:
            self.combat = CombatController(defender=self)
            self.combat.apply_tactic(self.tactic or BASELINE_TACTIC)
            if self.tactic is not None and self.tactic.name != BASELINE_TACTIC.name:
                self.combat._say(f"[combat] using {self.tactic_note or 'combat tactic ' + self.tactic.name}")
        return self.combat.tick(state, mining_hint=mining_hint)

    @property
    def in_combat(self) -> bool:
        return self.combat is not None and self.combat.phase != "idle"

    def nearest_threat(self, pos: dict[str, float] | None = None) -> tuple[ThreatZone | None, float]:
        p = pos or self.memory.last_pioneer_position
        px, py = float(p.get("x", 0.0)), float(p.get("y", 0.0))
        best: ThreatZone | None = None
        best_dist = float("inf")
        for z in self.memory.threat_zones.values():
            d = math.hypot(px - z.position["x"], py - z.position["y"])
            if d < best_dist:
                best_dist = d
                best = z
        return best, best_dist

    def _segment_hits_zone(
        self,
        start: dict[str, float],
        end: dict[str, float],
        zone: ThreatZone,
        margin_cm: float = 250.0,
    ) -> bool:
        sx, sy = float(start.get("x", 0.0)), float(start.get("y", 0.0))
        ex, ey = float(end.get("x", 0.0)), float(end.get("y", 0.0))
        zx, zy = zone.position["x"], zone.position["y"]
        dx, dy = ex - sx, ey - sy
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq < 1e-6:
            return math.hypot(sx - zx, sy - zy) < (zone.radius + margin_cm)
        t = max(0.0, min(1.0, ((zx - sx) * dx + (zy - sy) * dy) / seg_len_sq))
        closest_x = sx + t * dx
        closest_y = sy + t * dy
        return math.hypot(closest_x - zx, closest_y - zy) < (zone.radius + margin_cm)

    def compute_safe_waypoint(
        self,
        start: dict[str, float],
        goal: dict[str, float],
        margin_cm: float = 350.0,
    ) -> dict[str, float]:
        """If the straight path start->goal crosses a known ThreatZone, return a perpendicular detour waypoint."""
        blocking: ThreatZone | None = None
        sx, sy = float(start.get("x", 0.0)), float(start.get("y", 0.0))
        ex, ey = float(goal.get("x", 0.0)), float(goal.get("y", 0.0))

        best_d = float("inf")
        for zone in self.memory.threat_zones.values():
            if self._segment_hits_zone(start, goal, zone, margin_cm=margin_cm):
                d = math.hypot(zone.position["x"] - sx, zone.position["y"] - sy)
                if d < best_d:
                    best_d = d
                    blocking = zone

        if blocking is None:
            return dict(goal)

        dx, dy = ex - sx, ey - sy
        length = math.hypot(dx, dy) or 1.0
        # Perpendicular unit vector
        perp_x, perp_y = -dy / length, dx / length
        clearance = blocking.radius + margin_cm + 200.0

        cand_a = {
            "x": blocking.position["x"] + perp_x * clearance,
            "y": blocking.position["y"] + perp_y * clearance,
            "z": float(start.get("z", 0.0)),
        }
        cand_b = {
            "x": blocking.position["x"] - perp_x * clearance,
            "y": blocking.position["y"] - perp_y * clearance,
            "z": float(start.get("z", 0.0)),
        }
        dist_a = math.hypot(cand_a["x"] - sx, cand_a["y"] - sy) + math.hypot(ex - cand_a["x"], ey - cand_a["y"])
        dist_b = math.hypot(cand_b["x"] - sx, cand_b["y"] - sy) + math.hypot(ex - cand_b["x"], ey - cand_b["y"])
        return cand_a if dist_a <= dist_b else cand_b

    def trigger_xeno_zapper(self, threat: ThreatZone) -> dict[str, Any]:
        """Aim at the hostile creature and trigger the Xeno-Zapper combat/interact hook."""
        try:
            self.client.look(threat.position["x"], threat.position["y"], threat.position["z"], duration=0.8)
        except Exception:
            pass
        # Call physical combat/interact hook cleanly (works with live mod or future combat route)
        try:
            return self.client.interact(target_id=threat.threat_id)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def evaluate(self, state: dict[str, Any]) -> DefenseAction:
        """Assess nearby hostiles and pioneer health; engage with Xeno-Zapper or retreat if HP is low."""
        self.memory.update_from_state(state)
        pioneer = state.get("pioneer") or {}
        pos = pioneer.get("position") or self.memory.last_pioneer_position
        hp = float(pioneer.get("health", self.memory.pioneer_health))
        max_hp = max(1.0, float(pioneer.get("max_health", self.memory.pioneer_max_health)))

        threat, dist = self.nearest_threat(pos)
        if threat is None or dist > self.engage_range_cm:
            return DefenseAction(action="none")

        # Retreat if HP is critically low
        if (hp / max_hp) <= self.retreat_hp_ratio:
            px, py = float(pos.get("x", 0.0)), float(pos.get("y", 0.0))
            dx = px - threat.position["x"]
            dy = py - threat.position["y"]
            mag = math.hypot(dx, dy) or 1.0
            retreat_pos = {
                "x": px + (dx / mag) * self.retreat_distance_cm,
                "y": py + (dy / mag) * self.retreat_distance_cm,
                "z": float(pos.get("z", 0.0)),
            }
            self.threat_log.append(f"Retreating from {threat.creature_type} (HP {hp:.0f}/{max_hp:.0f})")
            try:
                self.client.move(retreat_pos["x"], retreat_pos["y"], retreat_pos["z"], acceptance_radius=200.0)
            except Exception:
                pass
            return DefenseAction(
                action="retreat",
                threat_id=threat.threat_id,
                waypoint=retreat_pos,
                reason=f"Low HP ({hp:.0f}/{max_hp:.0f}) near {threat.creature_type}",
            )

        # Engage hostile with Xeno-Zapper
        self.threat_log.append(f"Engaging {threat.creature_type} at {dist:.0f}cm with Xeno-Zapper")
        self.trigger_xeno_zapper(threat)
        return DefenseAction(
            action="engage_xeno_zapper",
            threat_id=threat.threat_id,
            reason=f"Hostile {threat.creature_type} within {dist:.0f}cm",
        )


# ---------------------------------------------------------------------------
# Real physical combat (live failure 2026-12-19 8:14 PM CT: pioneer lost ~32 HP to a
# hostile on the way to Limestone and powerwalked straight through it).
#
# Everything below uses only real player inputs: POST /api/input/key (LeftMouseButton
# swings, A/D strafe, Space jump, H holster toggle, RightMouseButton cancels a Build
# Gun hologram), POST /api/physical/equip_hand for the Xeno-Zapper, the
# NOTE: keys 1-0 are Satisfactory's BUILD GUN hotbar shortcuts, never weapon slots
# (live bug 2026-12-19 ~9:58 PM CT: "hotbar 1" opened a build hologram mid-fight).
# grounded /api/action/move, /api/physical/look, and /api/autopilot cancel (releases
# the held E and clears the move target WITHOUT pausing). No teleports, no kill API,
# no menus.
# ---------------------------------------------------------------------------

# Keys that select Build Gun hotbar slots in Satisfactory (never weapons / hand slots).
_DIGIT_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
BUILD_HOTBAR_KEYS = frozenset([str(d) for d in range(10)] + list(_DIGIT_WORDS))
HAND_STATE_KEYS = ("active_equipment", "equipped_equipment", "hand_equipment", "equipped_item",
                   "hand_item", "held_item")
MAX_WEAPON_SCROLL_STEPS = 3

CREATURE_LIST_KEYS = ("hostiles", "creatures", "enemies", "nearby_creatures", "nearby_hostiles",
                      "nearby_enemies")


def creature_list_from_state(state: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]]]:
    """Return (field name, creatures) if /api/state exposes a creature list, else (None, [])."""
    pioneer = state.get("pioneer") if isinstance(state.get("pioneer"), dict) else {}
    for container in (state, pioneer):
        for key in CREATURE_LIST_KEYS:
            if key in container and isinstance(container[key], list):
                return key, [c for c in container[key] if isinstance(c, dict)]
    return None, []


@dataclass
class CombatResult:
    active: bool = False
    started: bool = False
    finished: bool = False
    interrupted_mining: bool = False
    encounter: dict[str, Any] | None = None
    reason: str = ""


@dataclass
class CombatController:
    """Tick-driven physical combat state machine for the Defender.

    Phases: idle -> fighting -> (retreating) -> ending (holster) -> idle.
    """

    defender: "DefenderAgent"
    engage_range_cm: float = 1500.0
    safe_range_cm: float = 2500.0
    melee_min_cm: float = 200.0
    melee_max_cm: float = 350.0
    hp_drop_trigger: float = 3.0
    heal_hp: float = 50.0
    critical_hp: float = 25.0
    calm_seconds: float = 6.0
    calm_seconds_no_swings: float = 9.0
    max_combat_seconds: float = 60.0
    retreat_seconds: float = 7.0
    retreat_distance_cm: float = 2000.0
    regen_grace_s: float = 5.0
    tactic: CombatTactic = BASELINE_TACTIC
    retreat_hp: float = 35.0
    end_t: float | None = None
    retreat_dir: tuple[float, float] | None = None
    retreat_check_pos: dict[str, float] | None = None
    retreat_check_t: float = 0.0
    retreat_reaims: int = 0
    # ThreatScout: dedicated always-on watcher (separate from Builder / Defender) over the SML creature bridge
    scout: ThreatScout = field(default_factory=ThreatScout)
    scout_sighting: Any = None
    # clean disengage / respawn reset
    last_pos: dict[str, float] | None = None
    retreat_swings: int = 0
    evade_t: float = 0.0
    evade_target_id: str | None = None
    evade_until: dict[str, float] = field(default_factory=dict)
    evade_side: int = 1
    respawn_grace_until: float = -1.0   # game time until which combat stays suppressed after a respawn
    grace_logged: bool = False
    # build-hotbar-safe weapon equip + self-pause guard
    weapon_ready: bool = False
    _equip_endpoint_missing: bool = False
    pause_guard_active: bool = False

    phase: str = "idle"
    encounter: dict[str, Any] | None = None
    last_hp: float | None = None
    last_damage_t: float | None = None
    last_t: float | None = None
    start_t: float = 0.0
    retreat_t: float = 0.0
    swings: int = 0
    tick_in_combat: int = 0
    interrupted_mining: bool = False
    creature_field_reported: bool = False
    last_target: dict[str, Any] | None = None
    retreat_from: dict[str, float] | None = None
    log: list[str] = field(default_factory=list)

    def apply_tactic(self, tactic: CombatTactic) -> None:
        """Copy tactic knobs onto this controller (baseline tactic == original hard-coded values)."""
        self.tactic = tactic
        self.critical_hp = float(tactic.critical_hp)
        self.retreat_hp = float(tactic.retreat_hp)
        self.retreat_seconds = float(tactic.retreat_seconds)
        self.retreat_distance_cm = float(tactic.retreat_distance_cm)
        self.calm_seconds = float(tactic.calm_seconds)
        self.calm_seconds_no_swings = float(tactic.calm_seconds_no_swings)
        self.max_combat_seconds = float(tactic.max_combat_seconds)

    # ------------------------------------------------------------- helpers
    @property
    def client(self) -> PioneerClient:
        return self.defender.client

    def _say(self, msg: str) -> None:
        self.log.append(msg)
        print(msg, flush=True)

    def _key(self, key: str, action: str = "tap", hold_ms: int | None = None) -> None:
        if self._is_build_hotbar_key(key):
            # 1-0 are Build Gun hotbar shortcuts: pressing them opens a build hologram.
            self._say(f"[combat] refused build hotbar key {key!r}: combat never presses keys 1-0")
            return
        body: dict[str, Any] = {"key": key, "action": action}
        if hold_ms is not None:
            body["hold_ms"] = hold_ms
        try:
            self.client._request("POST", "/api/input/key", body)
        except Exception as exc:
            self._say(f"[combat] input key {key} {action} failed: {exc}")

    @staticmethod
    def _t(state: dict[str, Any]) -> float:
        try:
            return float(state.get("game_time_seconds") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _pos(state: dict[str, Any]) -> dict[str, float]:
        p = (state.get("pioneer") or {}).get("position") or {}
        return {"x": float(p.get("x", 0.0)), "y": float(p.get("y", 0.0)), "z": float(p.get("z", 0.0))}

    @staticmethod
    def _healing_items(state: dict[str, Any]) -> dict[str, int]:
        names = ("paleberry", "beryl nut", "bacon agaric", "medicinal inhaler")
        out: dict[str, int] = {}
        for s in (state.get("pioneer") or {}).get("inventory") or []:
            item = str(s.get("item") or "")
            if item.lower() in names and int(s.get("amount", 0)) > 0:
                out[item] = out.get(item, 0) + int(s.get("amount", 0))
        return out

    # ------------------------------------------- build-hotbar-safe weapon handling
    @staticmethod
    def _is_build_hotbar_key(key: Any) -> bool:
        k = str(key).strip().lower().replace(" ", "")
        if k in BUILD_HOTBAR_KEYS:
            return True
        return k.startswith("numpad") and k[6:] in _DIGIT_WORDS

    @staticmethod
    def hand_state(state: dict[str, Any]) -> tuple[str | None, bool | None, bool]:
        """(active hand item or None if not reported, hands_holstered or None, build_gun_equipped)."""
        pioneer = state.get("pioneer") if isinstance(state.get("pioneer"), dict) else {}
        hand: str | None = None
        for c in (pioneer, state):
            for k in HAND_STATE_KEYS:
                if k in c and c[k] is not None:
                    v = c[k]
                    if isinstance(v, dict):
                        v = v.get("item") or v.get("name") or v.get("class") or ""
                    hand = str(v)
                    break
            if hand is not None:
                break
        hol: bool | None = None
        for k in ("hands_holstered", "equipment_holstered", "holstered"):
            if isinstance(pioneer.get(k), bool):
                hol = pioneer[k]
                break
            if isinstance(state.get(k), bool):
                hol = state[k]
                break
        bg = bool(state.get("build_gun_equipped") or pioneer.get("build_gun_equipped"))
        return hand, hol, bg

    def _equip_hand_endpoint(self, item: str) -> dict[str, Any] | None:
        """POST /api/physical/equip_hand. None = the loaded mod has no such hook (404)."""
        if self._equip_endpoint_missing:
            return None
        fn = getattr(self.client, "equip_hand", None)
        try:
            if callable(fn):
                resp = fn(item)
            else:
                resp = self.client._request("POST", "/api/physical/equip_hand", {"item": item})
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not isinstance(resp, dict):
            return {"ok": False, "error": "unexpected response"}
        code = resp.get("status_code")
        if code == 404 or ("not found" in str(resp.get("error", "")).lower() and not resp.get("ok")):
            self._equip_endpoint_missing = True
            return None
        return resp

    def _ensure_weapon(self, state: dict[str, Any], force: bool = False) -> str:
        """Put the Xeno-Zapper in hand for combat WITHOUT ever pressing build hotbar keys 1-0.

        * Build Gun out (hologram) -> put it away: the equip_hand hook unequips it, otherwise a
          Right Click cancels the hologram / build mode.
        * Xeno-Zapper not in hand -> /api/physical/equip_hand {"item": "Xeno-Zapper"}.
        * No hook: H unholsters if holstered; mouse-wheel cycling only when the hand is reported.
        Returns a short description of what was done (for the combat log).
        """
        hand, hol, bg = self.hand_state(state)
        holding_zapper = hand is not None and "zapper" in hand.lower() and not hol
        if not force and not bg and holding_zapper:
            return "Xeno-Zapper already in hand"
        steps: list[str] = []
        resp = self._equip_hand_endpoint("Xeno-Zapper")
        if resp is not None and resp.get("ok"):
            steps.append("Xeno-Zapper via /api/physical/equip_hand"
                         + (" (Build Gun put away)" if bg else ""))
            self.weapon_ready = True
            return ", ".join(steps)
        if resp is not None:
            steps.append(f"equip_hand refused ({resp.get('reason') or resp.get('error') or 'not ok'})")
        if bg:
            self._key("RightMouseButton", "tap")
            steps.append("Build Gun hologram cancelled (Right Click)")
        if hol:
            self._key("H", "tap")  # holster toggle: unholster the hand equipment
            steps.append("unholstered (H)")
        if hand is not None and "zapper" not in hand.lower():
            for _ in range(MAX_WEAPON_SCROLL_STEPS):
                self._key("MouseScrollDown", "tap")
            steps.append(f"hand held {hand!r}; cycled hand equipment with the scroll wheel")
        elif not steps or (resp is None and not bg and not hol and hand is None):
            steps.append("Xeno-Zapper kept in hand (no build hotbar keys)")
        self.weapon_ready = True
        return ", ".join(steps)

    # ------------------------------------------- self-pause guard during combat
    def _autopilot_settings(self, paused: bool | None, auto_pause: bool | None) -> None:
        body: dict[str, Any] = {}
        if paused is not None:
            body["paused"] = bool(paused)
        if auto_pause is not None:
            body["auto_pause_on_manual_input"] = bool(auto_pause)
        try:
            fn = getattr(self.client, "autopilot_pause_settings", None)
            if callable(fn):
                fn(paused=paused, auto_pause_on_manual_input=auto_pause)
            else:
                self.client._request("POST", "/api/autopilot", body)
        except Exception as exc:
            self._say(f"[combat] autopilot settings {body} failed: {exc}")

    def _combat_pause_guard_on(self) -> None:
        """Entering combat: resume + stop the mod auto-pausing on (our own) movement keys."""
        if not self.pause_guard_active:
            self.pause_guard_active = True
            self._autopilot_settings(False, False)
            self._say("[combat] self-pause guard on: autopilot resumed, auto_pause_on_manual_input=false")

    def _combat_pause_guard_off(self) -> None:
        if self.pause_guard_active:
            self.pause_guard_active = False
            self._autopilot_settings(None, True)
            self._say("[combat] self-pause guard off: auto_pause_on_manual_input=true restored")

    def _check_self_pause(self, state: dict[str, Any]) -> bool:
        """During active combat, undo a 'Manual movement input detected' auto-pause at once.
        Returns True when the autopilot is paused for some OTHER (deliberate) reason."""
        if not state.get("autopilot_paused"):
            return False
        reason = str(state.get("pause_reason") or "").lower()
        if "manual movement input" in reason:
            self._autopilot_settings(False, False)
            self._say("[combat] autopilot self-paused (Manual movement input detected) during combat; "
                      "resumed immediately, auto_pause_on_manual_input=false")
            return False
        return True

    def nearest_hostile(self, state: dict[str, Any]) -> tuple[dict[str, Any] | None, float, str | None]:
        fieldname, creatures = creature_list_from_state(state)
        pos = self._pos(state)
        best, best_d = None, float("inf")
        for c in creatures:
            cp = c.get("position")
            if not isinstance(cp, dict):
                continue
            if c.get("hostile") is False or c.get("alive") is False or c.get("dead") is True:
                continue
            try:
                if "health" in c and float(c["health"]) <= 0:
                    continue
            except (TypeError, ValueError):
                pass
            d = math.sqrt((float(cp.get("x", 0)) - pos["x"]) ** 2 + (float(cp.get("y", 0)) - pos["y"]) ** 2
                          + (float(cp.get("z", 0)) - pos["z"]) ** 2)
            if d < best_d:
                best, best_d = c, d
        return best, best_d, fieldname

    def _look_at(self, target: dict[str, Any]) -> None:
        p = target.get("position") or {}
        try:
            self.client.look(float(p.get("x", 0)), float(p.get("y", 0)), float(p.get("z", 0)) + 50.0,
                             target_id=str(target.get("id")) if target.get("id") else None, duration=0.4)
        except Exception:
            pass

    def _look_sweep(self, state: dict[str, Any]) -> None:
        """No creature positions available: scan around (and behind) to find the attacker."""
        pioneer = state.get("pioneer") or {}
        yaw = float((pioneer.get("rotation") or {}).get("yaw", 0.0))
        tac = self.tactic
        if tac.sweep_step_deg == BASELINE_TACTIC.sweep_step_deg and tac.sweep_start_deg == BASELINE_TACTIC.sweep_start_deg:
            offsets: tuple[float, ...] = (180.0, 120.0, -120.0, 60.0, -60.0, 0.0)
        else:
            step = max(15.0, float(tac.sweep_step_deg))
            n = max(1, int(round(360.0 / step)))
            offsets = tuple(tac.sweep_start_deg - step * i for i in range(n))
        ang = math.radians(yaw + offsets[self.tick_in_combat % len(offsets)])
        pos = self._pos(state)
        try:
            self.client.look(pos["x"] + math.cos(ang) * 600.0, pos["y"] + math.sin(ang) * 600.0,
                             pos["z"] + 40.0, duration=0.4)
        except Exception:
            pass

    # ------------------------------------------------------------- main tick
    def tick(self, state: dict[str, Any], mining_hint: bool = False) -> CombatResult:
        pioneer = state.get("pioneer") or {}
        if not pioneer.get("present", True) or "health" not in pioneer:
            if self.phase == "idle":
                self._combat_pause_guard_off()
            return CombatResult(active=self.phase != "idle")
        if (state.get("autopilot_paused") and "manual movement input" in str(
                state.get("pause_reason") or "").lower()):
            # Sora's manual override (possibly mid-fight): yield; the planner hands back after 10s idle.
            return CombatResult(active=self.phase != "idle", reason="manual override")
        if state.get("autopilot_paused") and self.phase != "idle":
            if self._check_self_pause(state):
                return CombatResult(active=True, reason="autopilot paused")
        elif state.get("autopilot_paused") and "manual movement input" not in str(
                state.get("pause_reason") or "").lower():
            return CombatResult(active=False, reason="autopilot paused")
        hp = float(pioneer.get("health", 100.0))
        t = self._t(state)
        if self.last_t is not None and t < self.last_t - 1.0:
            # game time went backwards (load/new session): reset HP baseline
            self.last_hp = None
        self.last_t = t
        pos_now = self._pos(state)
        respawn = self._respawn_detected(state, hp, pos_now)
        self.last_pos = pos_now
        if respawn:
            self.last_damage_t = None
            self.evade_until.clear()
            self.respawn_grace_until = t + float(self.tactic.respawn_grace_s)
            self.grace_logged = False
            self._key("H", "tap")  # weapons holstered on respawn
            self._say(f"[combat] respawn detected (manual or automatic); weapons holstered, combat + ThreatScout "
                      f"suppressed for {self.tactic.respawn_grace_s:.0f}s grace (heal / reposition first)")
            if self.phase != "idle":
                # died / respawned mid-fight or mid-retreat: cancel combat at once and holster
                self.last_hp = hp
                return self._end(state, hp, t, "respawn detected (position jump / HP reset); combat cancelled",
                                 outcome="respawn_reset")
            self._combat_pause_guard_off()
            self.last_hp = hp
            prev_hp = hp
        if t < self.respawn_grace_until:
            # respawn grace: no preemptive or reactive combat, no swinging; planner handles healing / moving
            self.last_hp = hp
            if self.phase != "idle":
                return self._end(state, hp, t, "respawn grace period; combat cancelled", outcome="respawn_reset")
            if not self.grace_logged:
                self.grace_logged = True
            return CombatResult(active=False, reason="respawn grace")
        if self.respawn_grace_until > 0 and self.grace_logged:
            self.grace_logged = False
            pass  # keep last_hp so a hit on this very tick is still noticed
            self._say("[combat] respawn grace over; Defender + ThreatScout back on watch")

        prev_hp = self.last_hp
        self.last_hp = hp
        drop = (prev_hp - hp) if prev_hp is not None else 0.0
        damaged = drop >= self.hp_drop_trigger
        if (not damaged and drop > 0.5 and self.phase == "idle" and self.tactic.reengage_window_s > 0
                and self.end_t is not None and (t - self.end_t) <= self.tactic.reengage_window_s):
            damaged = True  # fresh out of combat: react to smaller follow-up hits too
        if damaged:
            self.last_damage_t = t

        target, dist, fieldname = self.nearest_hostile(state)
        if fieldname is None and not self.creature_field_reported:
            self.creature_field_reported = True
            self._say("[combat] /api/state has no creature/hostile list (C++ mod does not expose nearby "
                      "creatures); Defender uses HP-drop reactive defense + look sweep")

        # ThreatScout lookout: runs every tick, whatever the pioneer is doing.
        sighting = None
        if self.tactic.preemptive:
            sighting = self.scout.scan(state, self.tactic.preemptive_range_cm)
        self.scout_sighting = sighting

        if self.phase == "idle":
            if sighting is not None and not damaged:
                res = self._scout_interrupt(state, hp, t, sighting, mining_hint, fieldname)
                if res is not None:
                    return res
            hostile_close = target is not None and dist <= self.engage_range_cm
            if (hostile_close and self.tactic.preemptive and not damaged
                    and hp < self.retreat_hp + float(self.tactic.preemptive_hp_margin)):
                hostile_close = False  # low HP: don't pick the fight; reactive defense still answers a real hit
            if not (damaged or hostile_close):
                return CombatResult(active=False)
            hp_before = prev_hp if (damaged and prev_hp is not None) else hp
            return self._start(state, hp, t, target, dist,
                               reason=(f"hostile {target.get('type') or target.get('id') or 'creature'} at {dist:.0f}cm"
                                       if hostile_close else f"HP dropped {drop:.1f} ({prev_hp:.1f} -> {hp:.1f})"),
                               mining_hint=mining_hint, fieldname=fieldname, hp_before=hp_before)

        enc = self.encounter or {}
        enc["hp_min"] = min(float(enc.get("hp_min", hp)), hp)
        if target is not None:
            self.last_target = target
            enc["creature"] = str(target.get("type") or target.get("creature_type") or target.get("id") or "hostile")

        if self.phase == "evading":
            return self._evade_tick(state, hp, t, target, dist, damaged, fieldname)
        if self.phase == "retreating":
            return self._retreat_tick(state, hp, t, target, dist, fieldname)
        return self._fight_tick(state, hp, t, target, dist, damaged, fieldname)

    def _start(self, state, hp, t, target, dist, reason, mining_hint, fieldname,
               hp_before: float | None = None) -> CombatResult:
        mining = bool(state.get("is_mining")) or mining_hint
        self.interrupted_mining = mining
        pos = self._pos(state)
        self.encounter = {
            "creature": (str(target.get("type") or target.get("creature_type") or target.get("id"))
                         if target is not None else "unknown (no creature list in /api/state)"),
            "trigger": reason,
            "x": round(pos["x"]), "y": round(pos["y"]), "z": round(pos["z"]),
            "hp_start": round(hp_before if hp_before is not None else hp, 1), "hp_min": round(hp, 1),
            "creature_list_field": fieldname,
            "interrupted": "mining" if mining else ("travel" if (state.get("movement") or {}).get("has_target") else "idle"),
        }
        self.phase = "fighting"
        self.start_t = t
        self.swings = 0
        self.tick_in_combat = 0
        self.last_target = target
        # 1. interrupt travel / mining: cancel releases held E and clears move target, no pause
        try:
            self.client.autopilot("cancel")
        except Exception:
            pass
        self._key("E", "release")
        self._key("LeftMouseButton", "release")
        self._combat_pause_guard_on()
        # 2. get the Xeno-Zapper into the hand without build hotbar keys (1-0 = Build Gun hotbar)
        how = self._ensure_weapon(state, force=True)
        self._say(f"[combat] ENGAGE: {reason}; interrupted {self.encounter['interrupted']}; "
                  f"released E, cancelled move, weapon: {how}")
        # face + first swing right away
        self._fight_actions(state, target, dist, fieldname)
        self.tick_in_combat += 1
        return CombatResult(active=True, started=True, interrupted_mining=mining, reason=reason)

    def _fight_actions(self, state, target, dist, fieldname) -> None:
        pos = self._pos(state)
        if target is not None:
            self._look_at(target)
            tp = target.get("position") or {}
            if dist > self.melee_max_cm:
                # close to melee range: walk to a point ~280cm from the creature
                dx, dy = pos["x"] - float(tp.get("x", 0)), pos["y"] - float(tp.get("y", 0))
                n = math.hypot(dx, dy) or 1.0
                flank = math.radians(float(self.tactic.preemptive_flank_deg)) if self.tactic.preemptive else 0.0
                if flank:
                    # preemptive approach: come in at a flank angle (alternate side) instead of straight on,
                    # which also sidesteps a Hog charge line / Spitter shot line
                    side = 1.0 if (self.tick_in_combat // 2) % 2 == 0 else -1.0
                    a = flank * side
                    dx, dy = dx * math.cos(a) - dy * math.sin(a), dx * math.sin(a) + dy * math.cos(a)
                    n = math.hypot(dx, dy) or 1.0
                gx = float(tp.get("x", 0)) + dx / n * 280.0
                gy = float(tp.get("y", 0)) + dy / n * 280.0
                try:
                    self.client.move(gx, gy, float(tp.get("z", pos["z"])), acceptance_radius=80.0)
                except Exception:
                    pass
        else:
            self._look_sweep(state)
        # brief human-like evasion: strafe alternating sides, jump every 3rd tick
        tac = self.tactic
        if tac.strafe_mode != "none":
            if tac.strafe_mode == "left":
                strafe = "A"
            elif tac.strafe_mode == "right":
                strafe = "D"
            else:
                strafe = "A" if self.tick_in_combat % 2 == 0 else "D"
            self._key(strafe, "tap", hold_ms=int(tac.strafe_hold_ms))
        n_jump = int(tac.jump_every_n_ticks)
        if n_jump > 0 and self.tick_in_combat % n_jump == (2 if n_jump == 3 else n_jump - 1):
            self._key("Space", "tap", hold_ms=120)
        # swing with real left mouse button presses - but never into empty air: if the creature list
        # shows the target beyond Zapper reach, keep closing / strafing and hold the swing
        if (self.tactic.clean_disengage and target is not None and fieldname is not None
                and dist > self.tactic.swing_reach_cm):
            return
        for _ in range(max(1, int(tac.swings_per_tick))):
            self._key("LeftMouseButton", "tap", hold_ms=int(tac.swing_hold_ms))
            self.swings += 1

    def _fight_tick(self, state, hp, t, target, dist, damaged, fieldname) -> CombatResult:
        enc = self.encounter or {}
        heal = self._healing_items(state)
        # 5. low HP handling
        if hp < self.heal_hp and heal and not enc.get("heal_note"):
            enc["heal_note"] = True
            self._say(f"[combat] HP {hp:.0f} < {self.heal_hp:.0f}; healing items carried {heal}, but eating needs the "
                      "inventory menu / no physical eat input is exposed - not opening menus, keep fighting")
        if hp < self.critical_hp:
            self._say(f"[combat] HP critical ({hp:.0f}); breaking off and retreating")
            return self._begin_retreat(state, t, target)
        if hp < self.heal_hp and not heal and enc.get("hp_min", hp) < self.heal_hp and damaged and hp < self.retreat_hp:
            self._say(f"[combat] HP {hp:.0f} and still taking damage with no healing items; retreating")
            return self._begin_retreat(state, t, target)

        recently_hurt = self.last_damage_t is not None and (t - self.last_damage_t) <= self.regen_grace_s
        if target is not None and fieldname is not None and dist > self.safe_range_cm and not recently_hurt:
            return self._end(state, hp, t, "hostile gone / beyond safe range")
        if fieldname is not None and target is None and not recently_hurt and (t - self.start_t) >= 3.0:
            return self._end(state, hp, t, "no hostile left in creature list")

        if self.tactic.clean_disengage and fieldname is not None:
            since_dmg = (t - self.last_damage_t) if self.last_damage_t is not None else (t - self.start_t)
            if target is None and since_dmg >= 1.5 and (t - self.start_t) >= 1.5:
                return self._end(state, hp, t, "creature dead / gone from creature list; disengaging",
                                 outcome="disengaged")
            if (target is not None and dist > self.tactic.disengage_range_cm and self.swings > 0
                    and since_dmg >= self.tactic.disengage_no_damage_s):
                return self._end(state, hp, t,
                                 f"hostile {dist:.0f}cm away (> {self.tactic.disengage_range_cm:.0f}cm) and no damage "
                                 f"for {since_dmg:.1f}s; disengaging", outcome="disengaged")
        calm_needed = self.calm_seconds if self.swings > 0 else self.calm_seconds_no_swings
        since_damage = (t - self.last_damage_t) if self.last_damage_t is not None else (t - self.start_t)
        if (target is None or fieldname is None) and since_damage >= calm_needed:
            return self._end(state, hp, t, f"no damage for {since_damage:.1f}s (hostile dead or disengaged)")
        if (t - self.start_t) >= self.max_combat_seconds:
            return self._end(state, hp, t, "combat time limit")

        hand, hol, bg = self.hand_state(state)
        if bg or hol or (hand is not None and "zapper" not in hand.lower()):
            self._say(f"[combat] weapon check mid-fight: {self._ensure_weapon(state, force=True)}")
        self._fight_actions(state, target if target is not None else None, dist, fieldname)
        self.tick_in_combat += 1
        if self.tick_in_combat % 3 == 0:
            self._say(f"[combat] fighting: HP {hp:.0f}, swings {self.swings}, "
                      + (f"target at {dist:.0f}cm" if target is not None else "target position unknown (sweeping)"))
        return CombatResult(active=True, interrupted_mining=self.interrupted_mining)

    def _begin_retreat(self, state, t, target) -> CombatResult:
        self.phase = "retreating"
        self.retreat_t = t
        self.retreat_swings = 0
        pos = self._pos(state)
        src = (target or self.last_target or {}).get("position") if (target or self.last_target) else None
        if isinstance(src, dict):
            dx, dy = pos["x"] - float(src.get("x", 0)), pos["y"] - float(src.get("y", 0))
        else:
            yaw = float(((state.get("pioneer") or {}).get("rotation") or {}).get("yaw", 0.0))
            # unknown attacker: run back the way we face (behind us)
            dx, dy = -math.cos(math.radians(yaw)), -math.sin(math.radians(yaw))
        n = math.hypot(dx, dy) or 1.0
        dx, dy = dx / n, dy / n
        off = math.radians(float(self.tactic.retreat_heading_offset_deg))
        if off:
            dx, dy = dx * math.cos(off) - dy * math.sin(off), dx * math.sin(off) + dy * math.cos(off)
        self.retreat_dir = (dx, dy)
        self.retreat_check_pos = dict(pos)
        self.retreat_check_t = t
        self.retreat_reaims = 0
        wp = {"x": pos["x"] + dx * self.retreat_distance_cm, "y": pos["y"] + dy * self.retreat_distance_cm,
              "z": pos["z"]}
        try:
            self.client.move(wp["x"], wp["y"], wp["z"], acceptance_radius=200.0)
        except Exception:
            pass
        if self.tactic.retreat_fight_back:
            _, d0, f0 = self.nearest_hostile(state)
            self._retreat_fight_back(state, target, d0, f0)
        if self.encounter is not None:
            self.encounter["retreated"] = True
        return CombatResult(active=True, interrupted_mining=self.interrupted_mining, reason="retreat")

    def _retreat_fight_back(self, state, target, dist: float = float("inf"),
                            fieldname: str | None = None) -> None:
        """Face the attacker (if known, else look behind) and swing while running away.

        Clean break-off: only a short defensive burst (retreat_swing_burst swings total), and never
        into empty air (target beyond Zapper reach when the creature list is available).
        """
        tac = self.tactic
        if tac.clean_disengage:
            if self.retreat_swings >= int(tac.retreat_swing_burst):
                return
            if fieldname is not None and (target is None or dist > tac.swing_reach_cm):
                return
        if target is not None:
            self._look_at(target)
        elif self.retreat_dir is not None:
            pos = self._pos(state)
            dx, dy = self.retreat_dir
            try:  # unknown attacker: look back along the way we came (opposite the retreat heading)
                self.client.look(pos["x"] - dx * 600.0, pos["y"] - dy * 600.0, pos["z"] + 40.0, duration=0.3)
            except Exception:
                pass
        for _ in range(max(1, int(self.tactic.swings_per_tick))):
            if tac.clean_disengage and self.retreat_swings >= int(tac.retreat_swing_burst):
                break
            self._key("LeftMouseButton", "tap", hold_ms=int(self.tactic.swing_hold_ms))
            self.swings += 1
            self.retreat_swings += 1

    def _retreat_tick(self, state, hp, t, target, dist, fieldname: str | None = None) -> CombatResult:
        if (t - self.retreat_t) >= self.retreat_seconds or (target is not None and dist > self.safe_range_cm):
            return self._end(state, hp, t, "retreated", outcome="retreated")
        if self.tactic.clean_disengage:
            since_dmg = (t - self.last_damage_t) if self.last_damage_t is not None else (t - self.retreat_t)
            if fieldname is not None and target is None and (t - self.retreat_t) >= 1.5:
                return self._end(state, hp, t, "retreated; creature dead / gone, breaking off to heal",
                                 outcome="retreated")
            if (since_dmg >= self.tactic.retreat_break_no_damage_s
                    and (t - self.retreat_t) >= self.tactic.retreat_break_no_damage_s):
                return self._end(state, hp, t,
                                 f"retreated; no damage for {since_dmg:.1f}s, breaking off to heal",
                                 outcome="retreated")
        tac = self.tactic
        if tac.retreat_wall_avoid and self.retreat_dir is not None and self.retreat_check_pos is not None:
            pos = self._pos(state)
            if (t - self.retreat_check_t) >= tac.retreat_reaim_after_s:
                moved = math.hypot(pos["x"] - self.retreat_check_pos["x"], pos["y"] - self.retreat_check_pos["y"])
                self.retreat_check_pos = dict(pos)
                self.retreat_check_t = t
                if moved < 150.0:
                    # stalled against a wall/cliff: turn the retreat 90 deg, alternating sides
                    self.retreat_reaims += 1
                    turn = math.radians(90.0 if self.retreat_reaims % 2 == 1 else -90.0)
                    dx, dy = self.retreat_dir
                    self.retreat_dir = (dx * math.cos(turn) - dy * math.sin(turn),
                                        dx * math.sin(turn) + dy * math.cos(turn))
                    dx, dy = self.retreat_dir
                    try:
                        self.client.move(pos["x"] + dx * self.retreat_distance_cm,
                                         pos["y"] + dy * self.retreat_distance_cm, pos["z"],
                                         acceptance_radius=200.0)
                    except Exception:
                        pass
                    self._say(f"[combat] retreat stalled (moved {moved:.0f}cm); re-aiming retreat sideways "
                              f"(re-aim {self.retreat_reaims})")
        if tac.retreat_fight_back:
            self._retreat_fight_back(state, target, dist, fieldname)
        return CombatResult(active=True, interrupted_mining=self.interrupted_mining, reason="retreat")

    # ------------------------------------------------------------- respawn reset
    def _respawn_detected(self, state, hp: float, pos: dict[str, float]) -> bool:
        pioneer = state.get("pioneer") or {}
        if pioneer.get("is_dead") is True and self.phase != "idle":
            return True
        if self.last_pos is not None:
            jump = math.sqrt((pos["x"] - self.last_pos["x"]) ** 2 + (pos["y"] - self.last_pos["y"]) ** 2
                             + (pos["z"] - self.last_pos["z"]) ** 2)
            if jump > 5000.0:
                return True
        prev = self.last_hp
        if prev is not None and prev <= 0.5 and hp > 0.5:
            return True
        return False

    # ------------------------------------------------------------- ThreatScout interrupt / preemptive
    def _scout_interrupt(self, state, hp, t, sighting, mining_hint, fieldname) -> CombatResult | None:
        """ThreatScout spotted a hostile in watch range while idle: interrupt the current task and send
        the Defender at it (first strike) or go around it (low HP / Alpha)."""
        tac = self.tactic
        cid = sighting.creature_id
        if self.evade_until.get(cid, -1.0) > t:
            return None  # already going around this one
        gate = self.retreat_hp + float(tac.preemptive_hp_margin)
        low_hp = hp < gate
        alpha = sighting.high_threat and bool(tac.preemptive_evade_alphas)
        self.scout.interrupts += 1
        if low_hp:
            # not healthy enough to pick a fight: do not interrupt; keep healing / the current task and let the
            # proven reactive defense handle an actual attack (sandbox: circling away at low HP drew extra hits)
            return None
        if alpha:
            return self._begin_evade(state, hp, t, sighting, mining_hint, fieldname, "high-threat Alpha")
        target = sighting.creature
        reason = (f"ThreatScout spotted hostile {sighting.label} at {sighting.distance_cm:.0f}cm before any hit; "
                  f"interrupting task -> preemptive first strike")
        res = self._start(state, hp, t, target, sighting.distance_cm, reason=reason, mining_hint=mining_hint,
                          fieldname=fieldname or sighting.field, hp_before=hp)
        if self.encounter is not None:
            self.encounter["preemptive"] = True
            self.encounter["trigger_source"] = "threat_scout"
        return res

    def _begin_evade(self, state, hp, t, sighting, mining_hint, fieldname, why) -> CombatResult:
        mining = bool(state.get("is_mining")) or mining_hint
        self.interrupted_mining = mining
        pos = self._pos(state)
        self.encounter = {
            "creature": sighting.label,
            "trigger": f"ThreatScout spotted hostile {sighting.label} at {sighting.distance_cm:.0f}cm; "
                       f"preemptive evade ({why})",
            "x": round(pos["x"]), "y": round(pos["y"]), "z": round(pos["z"]),
            "hp_start": round(hp, 1), "hp_min": round(hp, 1),
            "creature_list_field": fieldname or sighting.field,
            "interrupted": "mining" if mining else ("travel" if (state.get("movement") or {}).get("has_target") else "idle"),
            "preemptive": True, "trigger_source": "threat_scout",
        }
        self.phase = "evading"
        self.start_t = t
        self.evade_t = t
        self.swings = 0
        self.tick_in_combat = 0
        self.last_target = sighting.creature
        self.evade_target_id = sighting.creature_id
        self.evade_side = -self.evade_side
        try:
            self.client.autopilot("cancel")
        except Exception:
            pass
        self._key("E", "release")
        self._say(f"[threat-scout] spotted hostile {sighting.label} at {sighting.distance_cm:.0f}cm; {why}: "
                  f"not picking the fight, going around it before aggro (interrupted {self.encounter['interrupted']})")
        self._evade_move(state, sighting.creature)
        return CombatResult(active=True, started=True, interrupted_mining=mining, reason="preemptive evade")

    def _evade_move(self, state, target) -> None:
        """Walk a wide arc around the creature: sideways component plus a little away from it."""
        pos = self._pos(state)
        tp = (target or {}).get("position") or {}
        dx, dy = pos["x"] - float(tp.get("x", pos["x"])), pos["y"] - float(tp.get("y", pos["y"]))
        n = math.hypot(dx, dy)
        if n < 1.0:
            yaw = float(((state.get("pioneer") or {}).get("rotation") or {}).get("yaw", 0.0))
            dx, dy, n = -math.cos(math.radians(yaw)), -math.sin(math.radians(yaw)), 1.0
        ax, ay = dx / n, dy / n                  # away from creature
        sx, sy = -ay * self.evade_side, ax * self.evade_side   # perpendicular
        vx, vy = sx + 0.35 * ax, sy + 0.35 * ay
        m = math.hypot(vx, vy) or 1.0
        d = float(self.tactic.preemptive_evade_distance_cm)
        try:
            self.client.move(pos["x"] + vx / m * d, pos["y"] + vy / m * d, pos["z"], acceptance_radius=200.0)
        except Exception:
            pass

    def _evade_tick(self, state, hp, t, target, dist, damaged, fieldname) -> CombatResult:
        tac = self.tactic
        if damaged:
            self._say(f"[combat] took a hit while going around (HP {hp:.0f}); switching to defense")
            if hp < self.critical_hp or hp < self.retreat_hp:
                self.phase = "fighting"
                return self._begin_retreat(state, t, target)
            self.phase = "fighting"
            self._combat_pause_guard_on()
            self._say(f"[combat] weapon: {self._ensure_weapon(state, force=True)}")
            return self._fight_tick(state, hp, t, target, dist, damaged, fieldname)
        gone = fieldname is not None and target is None
        far = target is not None and dist > max(tac.preemptive_range_cm, 0.0) + 700.0
        if gone or far or (t - self.evade_t) >= tac.preemptive_evade_seconds:
            if self.evade_target_id:
                self.evade_until[self.evade_target_id] = t + 20.0
            why = "hostile gone" if gone else ("cleared the hostile" if far else "evade time limit")
            return self._end(state, hp, t, f"went around: {why}", outcome="evaded")
        self._evade_move(state, target if target is not None else self.last_target)
        return CombatResult(active=True, interrupted_mining=self.interrupted_mining, reason="preemptive evade")

    def _end(self, state, hp, t, why, outcome: str | None = None) -> CombatResult:
        enc = dict(self.encounter or {})
        # release any held combat inputs, then holster (H) back to empty hands / chisel before resuming
        for k in ("LeftMouseButton", "A", "D", "Space"):
            self._key(k, "release")
        self._key("H", "tap")
        enc["hp_end"] = round(hp, 1)
        enc["hp_lost"] = round(max(0.0, float(enc.get("hp_start", hp)) - float(enc.get("hp_min", hp))), 1)
        enc["duration_s"] = round(t - self.start_t, 1)
        enc["swings"] = self.swings
        if outcome is None:
            outcome = "fought_off" if self.swings > 0 else "ended"
        enc["outcome"] = outcome
        enc["end_reason"] = why
        if isinstance(self.last_target, dict) and isinstance(self.last_target.get("position"), dict):
            enc["target_position"] = dict(self.last_target["position"])  # where the enemy was last seen (remains spot)
        self._say(f"[combat] END: {why}; outcome {outcome}; HP lost {enc['hp_lost']}, swings {self.swings}; "
                  f"holstered (H) -> chisel/empty hand; resuming {enc.get('interrupted', 'goal')}")
        interrupted = self.interrupted_mining
        self.phase = "idle"
        self.encounter = None
        self.interrupted_mining = False
        self.swings = 0
        self.end_t = t
        self.weapon_ready = False
        self._combat_pause_guard_off()
        return CombatResult(active=False, finished=True, interrupted_mining=interrupted, encounter=enc, reason=why)


# ------------------------------------------- nearest-only enemy remains pickup
REMAINS_CLOSE_CM = 500.0    # only remains right next to the pioneer; never chase farther
REMAINS_REACH_CM = 300.0    # interact reach is 350 cm in the mod
REMAINS_THREAT_CM = 1500.0  # a live hostile this close: safety wins
_REMAINS_LIST_KEYS = ("nearby_remains", "remains", "nearby_pickups", "dropped_items", "nearby_dropped_items")


def combat_was_kill(enc: dict[str, Any] | None) -> bool:
    """Combat ended with the enemy dead / gone after fighting (not a retreat, evade or respawn)."""
    if not enc or str(enc.get("outcome") or "") in ("retreated", "respawn_reset", "evaded"):
        return False
    why = str(enc.get("end_reason") or "").lower()
    if any(w in why for w in ("retreat", "respawn", "evad")):
        return False
    return "dead" in why or "no hostile left" in why or int(enc.get("swings") or 0) > 0


def _xyz_of(obj: Any) -> tuple[float, float, float] | None:
    p = obj.get("position") if isinstance(obj, dict) and isinstance(obj.get("position"), dict) else obj
    try:
        return float(p["x"]), float(p["y"]), float(p.get("z", 0.0))
    except (KeyError, TypeError, ValueError):
        return None


def remains_candidates(state: dict[str, Any], kill: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Dropped remains / items the bridge lists, dead creature bodies, and the kill spot."""
    out: list[dict[str, Any]] = []
    pioneer = state.get("pioneer") if isinstance(state.get("pioneer"), dict) else {}
    for container in (state, pioneer):
        for key in _REMAINS_LIST_KEYS:
            for it in container.get(key) if isinstance(container.get(key), list) else []:
                if not isinstance(it, dict):
                    continue
                p = _xyz_of(it)
                text = " ".join(str(it.get(k) or "") for k in ("item", "name", "kind", "type", "class_name")).lower()
                if p and ("remain" in text or "dropped" in text or key in ("nearby_remains", "remains")):
                    out.append({"id": it.get("id"), "pos": p})
    for c in creature_list_from_state(state)[1]:
        dead = c.get("alive") is False or c.get("dead") is True or c.get("is_dead") is True
        p = _xyz_of(c)
        if dead and p:
            out.append({"id": None, "pos": p})
    p = _xyz_of(kill.get("target_position")) if kill else None
    if p:
        out.append({"id": None, "pos": p})
    return out


def nearest_close_remains(state: dict[str, Any], kill: dict[str, Any] | None = None
                          ) -> tuple[dict[str, Any] | None, float]:
    """Nearest remains within REMAINS_CLOSE_CM of the pioneer, else (None, distance to nearest)."""
    pos = _xyz_of(state.get("pioneer") or {})
    best, best_d = None, float("inf")
    if pos is not None:
        for c in remains_candidates(state, kill):
            d = math.dist(pos, c["pos"])
            if d < best_d:
                best, best_d = c, d
    return (best, best_d) if best_d <= REMAINS_CLOSE_CM else (None, best_d)


def remains_blocked_by(state: dict[str, Any]) -> str:
    """Why remains pickup must not run now (Sora's override or safety), or ""."""
    from agent.hazard_avoidance import hazards_from_state, in_gas_flag, nearest_hostile_distance_cm
    if state.get("autopilot_paused") and "manual movement input" not in str(state.get("pause_reason") or "").lower():
        return "autopilot paused (Sora's override)"
    if any(isinstance(c, dict) and str(c.get("text", "")).strip() for c in state.get("commands") or []):
        return "new command from Sora"
    d = nearest_hostile_distance_cm(state)
    if d is not None and d <= REMAINS_THREAT_CM:
        return f"hostile {d:.0f}cm away"
    if in_gas_flag(state) or hazards_from_state(state):
        return "poison gas"
    return ""
