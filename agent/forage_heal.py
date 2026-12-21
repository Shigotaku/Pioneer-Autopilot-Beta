"""ForageHeal: physical berry foraging and eating for emergency healing.

Standalone module (not yet wired into health.py / planner.py / defender.py).

Physical, human-like healing only:
  * equip the healing consumable into the hand slot, press Left Click
    (LeftMouseButton) to eat it, wait for the eating animation, verify HP went up
    and/or the item count went down, then holster (H) or re-equip the Xeno-Zapper
    (hotbar 1) if danger is still around;
  * when HP is low and no healing items are carried, walk to the nearest known
    berry / nut / agaric bush that is not inside a danger zone, pick it with E
    (opportunistic pickup also grabs berries in the immediate path), then eat.

Never injects HP, never spawns items, never opens menus.

What the live mod supports today (checked 2026-12-19):
  * /api/state -> pioneer.health / max_health / inventory[{item, class, amount}],
    last_pickup, opportunistic_pickup. No hand-slot readout, no nearby forage list.
  * POST /api/input/key {key, action: tap|press|release, hold_ms} for real keys.
  * POST /api/action/move for grounded walking, POST /api/physical/interact for
    useable actors within 350 cm (item pickups are collected with PickUpItem).
  * There is NO endpoint that puts a consumable from the inventory into the hand
    slot, and hotbar keys only select equipment already slotted. So equipping a
    berry needs a small C++ hook (see EQUIP_HAND_PATHS / FORAGE_STATE_KEYS).
    Until that exists this module refuses to press Left Click unless the hand is
    confirmed to hold the healing item, so it never swings the Xeno-Zapper by
    mistake.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Healing items
# ---------------------------------------------------------------------------

# canonical name -> heal amount (HP)
HEAL_VALUES: dict[str, float] = {
    "Paleberry": 10.0,
    "Beryl Nut": 5.0,
    "Bacon Agaric": 20.0,
    "Medicinal Inhaler": 100.0,
}

# accepted inventory names / descriptor classes (lower-case) -> canonical name
_ITEM_ALIASES: dict[str, str] = {
    "paleberry": "Paleberry",
    "paleberries": "Paleberry",
    "desc_berry": "Paleberry",
    "berry": "Paleberry",
    "beryl nut": "Beryl Nut",
    "berylnut": "Beryl Nut",
    "desc_nut": "Beryl Nut",
    "nut": "Beryl Nut",
    "bacon agaric": "Bacon Agaric",
    "baconagaric": "Bacon Agaric",
    "desc_shroom": "Bacon Agaric",
    "shroom": "Bacon Agaric",
    "medicinal inhaler": "Medicinal Inhaler",
    "desc_healthpack": "Medicinal Inhaler",
}

# Healing items a bush/plant gives (Medicinal Inhaler is crafted, not foraged)
FORAGE_ITEMS: tuple[str, ...] = ("Paleberry", "Beryl Nut", "Bacon Agaric")

EMERGENCY_HP = 50.0          # below this: eat right away, biggest heal first
SAFE_HP = 70.0              # eat until at least this HP
EAT_ANIMATION_S = 2.2       # eating animation length to wait after Left Click
VERIFY_TIMEOUT_S = 2.0      # extra polling window for HP / inventory to update
POLL_INTERVAL_S = 0.25
PICKUP_REACH_CM = 300.0     # interact reach is 350 cm in the mod
FORAGE_SEARCH_RADIUS_CM = 15000.0
DEFAULT_DANGER_RADIUS_CM = 3000.0
MAX_EAT_PER_CALL = 6
MAX_SCROLL_STEPS = 10

# Optional future C++ hooks (not present in the current mod build).
EQUIP_HAND_PATHS: tuple[str, ...] = ("/api/physical/equip_hand", "/api/physical/equip_hand_item")
FORAGE_STATE_KEYS: tuple[str, ...] = (
    "berries", "nearby_forage", "nearby_berries", "berry_bushes", "forage", "nearby_pickups", "nearby_foliage",
)
HAND_STATE_KEYS: tuple[str, ...] = (
    "hand_item", "equipped_equipment", "hand_equipment", "active_equipment", "equipped_item", "held_item",
)


def canonical_item(name: Any) -> str | None:
    """Map an inventory name or descriptor class to a canonical healing item name."""
    if name is None:
        return None
    key = str(name).strip().lower()
    if key.endswith("_c"):
        key = key[:-2]
    return _ITEM_ALIASES.get(key)


def _pioneer(state: dict[str, Any]) -> dict[str, Any]:
    p = state.get("pioneer")
    return p if isinstance(p, dict) else {}


def hp_of(state: dict[str, Any]) -> tuple[float, float]:
    p = _pioneer(state)
    try:
        hp = float(p.get("health", 100.0))
    except (TypeError, ValueError):
        hp = 100.0
    try:
        max_hp = float(p.get("max_health", 100.0) or 100.0)
    except (TypeError, ValueError):
        max_hp = 100.0
    return hp, max(1.0, max_hp)


def position_of(state: dict[str, Any]) -> tuple[float, float, float] | None:
    return _xyz(_pioneer(state).get("position"))


def _xyz(v: Any) -> tuple[float, float, float] | None:
    if isinstance(v, dict):
        try:
            return float(v.get("x", 0.0)), float(v.get("y", 0.0)), float(v.get("z", 0.0))
        except (TypeError, ValueError):
            return None
    if isinstance(v, (list, tuple)) and len(v) >= 2:
        try:
            return float(v[0]), float(v[1]), float(v[2]) if len(v) > 2 else 0.0
        except (TypeError, ValueError):
            return None
    return None


def healing_inventory(state: dict[str, Any]) -> dict[str, int]:
    """Counts of healing items carried, keyed by canonical name."""
    out: dict[str, int] = {}
    for stack in _pioneer(state).get("inventory") or []:
        if not isinstance(stack, dict):
            continue
        name = canonical_item(stack.get("item")) or canonical_item(stack.get("class"))
        if not name:
            continue
        try:
            amt = int(stack.get("amount", 0))
        except (TypeError, ValueError):
            amt = 0
        if amt > 0:
            out[name] = out.get(name, 0) + amt
    return out


def in_danger(state: dict[str, Any], context: dict[str, Any] | None = None) -> bool:
    """True if the pioneer is in combat / retreating / has a hostile close by."""
    ctx = context or {}
    for src in (ctx, state):
        if src.get("in_combat") or src.get("under_attack") or src.get("retreating"):
            return True
        if str(src.get("mode") or "").lower() in ("retreat", "combat", "fight"):
            return True
    for key in ("nearby_creatures", "hostiles", "creatures", "nearby_hostiles"):
        for c in state.get(key) or []:
            if not isinstance(c, dict):
                continue
            try:
                dist = float(c.get("distance", 1e9))
            except (TypeError, ValueError):
                dist = 1e9
            aggro = str(c.get("state") or c.get("controller_state") or "").lower()
            if dist <= 3000.0 or any(w in aggro for w in ("attack", "aggro", "chase", "combat")):
                return True
    return False


def is_dead(state: dict[str, Any]) -> bool:
    hp, _ = hp_of(state)
    p = _pioneer(state)
    return hp <= 0.0 or p.get("present") is False or bool(p.get("dead"))


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

def target_hp(state: dict[str, Any], danger: bool, safe_hp: float = SAFE_HP) -> float:
    """HP to eat up to: full when out of danger, safe_hp while in danger."""
    _, max_hp = hp_of(state)
    return max_hp if not danger else min(safe_hp, max_hp)


def choose_eats(
    inventory: dict[str, int],
    hp: float,
    goal_hp: float,
    max_hp: float,
    emergency: bool,
    max_items: int = MAX_EAT_PER_CALL,
) -> list[str]:
    """Pick which carried healing items to eat, in order.

    Non-emergency: smallest item that still helps, to waste as little healing as
    possible (Beryl Nut +5 before Paleberry +10 before Bacon Agaric +20).
    Emergency (HP < 50): biggest heal first so HP climbs fast.
    The Medicinal Inhaler is kept for emergencies / big deficits.
    """
    inv = dict(inventory)
    eats: list[str] = []
    cur = hp
    small_first = ("Beryl Nut", "Paleberry", "Bacon Agaric", "Medicinal Inhaler")
    big_first = ("Bacon Agaric", "Paleberry", "Beryl Nut", "Medicinal Inhaler")
    while cur < goal_hp and len(eats) < max_items:
        missing = min(goal_hp, max_hp) - cur
        order = big_first if emergency else small_first
        pick = None
        if not emergency:
            # Prefer the smallest item that does not overshoot max HP; else smallest available.
            avail = [n for n in order if inv.get(n, 0) > 0]
            if "Medicinal Inhaler" in avail and missing < 50.0 and len(avail) > 1:
                avail.remove("Medicinal Inhaler")
            no_waste = [n for n in avail if HEAL_VALUES[n] <= missing or cur + HEAL_VALUES[n] <= max_hp]
            pick = (no_waste or avail or [None])[0]
        else:
            for n in order:
                if inv.get(n, 0) > 0:
                    pick = n
                    break
        if pick is None:
            break
        eats.append(pick)
        inv[pick] -= 1
        cur += HEAL_VALUES[pick]
    return eats


def should_heal(
    state: dict[str, Any],
    context: dict[str, Any] | None = None,
    *,
    emergency_hp: float = EMERGENCY_HP,
    safe_hp: float = SAFE_HP,
) -> bool:
    """True when HP is below the safe level (or emergency) and the pioneer is alive.

    Below safe_hp -> heal. Below emergency_hp -> heal urgently (also forage).
    """
    if is_dead(state):
        return False
    hp, max_hp = hp_of(state)
    return hp < min(safe_hp, max_hp) or hp < emergency_hp


# ---------------------------------------------------------------------------
# Forage targets
# ---------------------------------------------------------------------------

@dataclass
class ForageSpot:
    id: str
    item: str
    x: float
    y: float
    z: float
    distance: float
    source: str = "state"
    raw: dict[str, Any] = field(default_factory=dict)


def _forage_item_of(entry: dict[str, Any]) -> str | None:
    for k in ("item", "resource", "name", "class", "item_class", "class_name", "type", "kind"):
        n = canonical_item(entry.get(k))
        if n in FORAGE_ITEMS:
            return n
        v = str(entry.get(k) or "").lower()
        if "paleberry" in v or "berry" in v:
            return "Paleberry"
        if "beryl" in v or "nut" in v:
            return "Beryl Nut"
        if "agaric" in v or "shroom" in v or "mushroom" in v:
            return "Bacon Agaric"
    return None


def collect_forage_spots(
    state: dict[str, Any],
    known_bushes: list[dict[str, Any]] | None = None,
) -> list[ForageSpot]:
    """Gather candidate berry/nut/agaric spots from state (future nearby_forage hook),
    remembered bushes, and the last pickup if it was a healing item."""
    pos = position_of(state)
    spots: list[ForageSpot] = []
    seen: set[tuple[int, int]] = set()

    def add(entry: Any, source: str) -> None:
        if not isinstance(entry, dict):
            return
        if entry.get("picked") or entry.get("depleted") or entry.get("collected"):
            return
        item = _forage_item_of(entry)
        if item is None:
            return
        xyz = _xyz(entry.get("position")) or _xyz(entry)
        if xyz is None:
            return
        key = (round(xyz[0] / 50.0), round(xyz[1] / 50.0))
        if key in seen:
            return
        seen.add(key)
        if "distance" in entry:
            try:
                dist = float(entry["distance"])
            except (TypeError, ValueError):
                dist = math.dist(pos, xyz) if pos else 0.0
        else:
            dist = math.dist(pos, xyz) if pos else 0.0
        spots.append(ForageSpot(
            id=str(entry.get("id") or f"{source}_{len(spots) + 1}"),
            item=item, x=xyz[0], y=xyz[1], z=xyz[2], distance=dist, source=source, raw=entry,
        ))

    for key in FORAGE_STATE_KEYS:
        for e in state.get(key) or []:
            add(e, key)
    for e in known_bushes or []:
        add(e, "known")
    # NOTE: state["last_pickup"] is deliberately NOT a forage target. It marks a spot that was
    # ALREADY picked (live bug 2026-12-19: hunt kept returning to the harvested Paleberry bush).
    # BerryHunter records it as depleted instead.
    return spots


def _danger_circles(
    state: dict[str, Any],
    danger_zones: list[dict[str, Any]] | None,
) -> list[tuple[float, float, float]]:
    circles: list[tuple[float, float, float]] = []

    def add(z: Any, default_r: float) -> None:
        if not isinstance(z, dict):
            return
        xyz = _xyz(z.get("position")) or _xyz(z)
        if xyz is None:
            return
        try:
            r = float(z.get("radius", z.get("radius_cm", default_r)) or default_r)
        except (TypeError, ValueError):
            r = default_r
        circles.append((xyz[0], xyz[1], r))

    for z in danger_zones or []:
        add(z, DEFAULT_DANGER_RADIUS_CM)
    for z in state.get("danger_zones") or []:
        add(z, DEFAULT_DANGER_RADIUS_CM)
    for key in ("nearby_creatures", "hostiles", "creatures", "nearby_hostiles"):
        for c in state.get(key) or []:
            add(c, 2000.0)
    return circles


def select_forage_target(
    state: dict[str, Any],
    known_bushes: list[dict[str, Any]] | None = None,
    danger_zones: list[dict[str, Any]] | None = None,
    *,
    search_radius_cm: float = FORAGE_SEARCH_RADIUS_CM,
    depleted: "DepletedSpots | None" = None,
) -> ForageSpot | None:
    """Nearest forage spot within range that is not inside a danger zone / near a hostile
    and is not a depleted (already harvested / empty) spot."""
    circles = _danger_circles(state, danger_zones)
    best: ForageSpot | None = None
    for s in collect_forage_spots(state, known_bushes):
        if s.distance > search_radius_cm:
            continue
        if depleted is not None and depleted.is_depleted((s.x, s.y, s.z)):
            continue
        if any(math.hypot(s.x - cx, s.y - cy) <= r for cx, cy, r in circles):
            continue
        if best is None or s.distance < best.distance:
            best = s
    return best


@dataclass
class HealPlan:
    action: str                     # "none" | "eat" | "forage" | "no_healing_available"
    reason: str = ""
    hp: float = 100.0
    max_hp: float = 100.0
    emergency: bool = False
    in_danger: bool = False
    goal_hp: float = 100.0
    eats: list[str] = field(default_factory=list)
    forage_target: ForageSpot | None = None
    inventory: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "hp": self.hp,
            "max_hp": self.max_hp,
            "emergency": self.emergency,
            "in_danger": self.in_danger,
            "goal_hp": self.goal_hp,
            "eats": list(self.eats),
            "forage_target": None if self.forage_target is None else {
                "id": self.forage_target.id, "item": self.forage_target.item,
                "x": self.forage_target.x, "y": self.forage_target.y, "z": self.forage_target.z,
                "distance": self.forage_target.distance, "source": self.forage_target.source,
            },
            "inventory": dict(self.inventory),
        }


def plan_heal_or_forage(
    state: dict[str, Any],
    context: dict[str, Any] | None = None,
    *,
    known_bushes: list[dict[str, Any]] | None = None,
    danger_zones: list[dict[str, Any]] | None = None,
    emergency_hp: float = EMERGENCY_HP,
    safe_hp: float = SAFE_HP,
) -> HealPlan:
    """Decide: do nothing, eat carried healing items, or go forage a bush."""
    hp, max_hp = hp_of(state)
    danger = in_danger(state, context)
    inv = healing_inventory(state)
    emergency = hp < emergency_hp
    goal = target_hp(state, danger, safe_hp)
    plan = HealPlan(action="none", hp=hp, max_hp=max_hp, emergency=emergency,
                    in_danger=danger, goal_hp=goal, inventory=inv)
    if is_dead(state):
        plan.reason = "pioneer is dead or not present"
        return plan
    if not should_heal(state, context, emergency_hp=emergency_hp, safe_hp=safe_hp):
        plan.reason = f"HP {hp:.0f}/{max_hp:.0f} is safe"
        return plan
    if sum(inv.values()) > 0:
        plan.eats = choose_eats(inv, hp, goal, max_hp, emergency)
        if plan.eats:
            plan.action = "eat"
            plan.reason = (f"{'emergency: ' if emergency else ''}HP {hp:.0f}/{max_hp:.0f}; eat "
                           + ", ".join(plan.eats) + f" to reach {goal:.0f}")
            return plan
    target = select_forage_target(state, known_bushes, danger_zones)
    if target is not None:
        plan.action = "forage"
        plan.forage_target = target
        plan.reason = (f"HP {hp:.0f}/{max_hp:.0f} with no healing items; forage {target.item} "
                       f"at {target.distance / 100:.0f} m")
        return plan
    plan.action = "no_healing_available"
    plan.reason = (f"HP {hp:.0f}/{max_hp:.0f} with no healing items and no known safe berry bush "
                   "(nearby forage is not exposed by /api/state yet)")
    return plan


# ---------------------------------------------------------------------------
# Physical execution
# ---------------------------------------------------------------------------

def _ok(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("ok") is False:
        return False
    code = resp.get("status_code")
    if isinstance(code, int) and code >= 400:
        return False
    return True


def hand_item(state: dict[str, Any]) -> str | None:
    """Equipped hand item if /api/state reports it; None when not reported."""
    p = _pioneer(state)
    for c in (p, state):
        for k in HAND_STATE_KEYS:
            if k in c and c[k] is not None:
                v = c[k]
                if isinstance(v, dict):
                    v = v.get("item") or v.get("name") or v.get("class") or ""
                if isinstance(v, list):
                    v = ", ".join(str(x.get("item", x) if isinstance(x, dict) else x) for x in v)
                return str(v)
    for k in ("hands_holstered", "equipment_holstered", "holstered"):
        if state.get(k) is True or p.get(k) is True:
            return ""
    return None


class ForageHealer:
    """Executes physical eating / foraging through the mod's real input endpoints."""

    def __init__(
        self,
        client: Any,
        *,
        sleep: Callable[[float], None] = time.sleep,
        eat_animation_s: float = EAT_ANIMATION_S,
        verify_timeout_s: float = VERIFY_TIMEOUT_S,
        allow_unverified_click: bool = False,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.client = client
        self.sleep = sleep
        self.eat_animation_s = eat_animation_s
        self.verify_timeout_s = verify_timeout_s
        # Kept False on purpose: clicking without knowing what is in hand could swing a weapon.
        self.allow_unverified_click = allow_unverified_click
        self.log_lines: list[str] = []
        self._log = log
        self._equip_endpoint: str | None = None
        self._equip_endpoint_missing = False
        self.known_bushes: list[dict[str, Any]] = []
        self.depleted = DepletedSpots()
        self._seen_pickups: set[tuple[int, int, str]] = set()

    # ---- plumbing -------------------------------------------------------
    def say(self, msg: str) -> None:
        self.log_lines.append(msg)
        if self._log:
            self._log(msg)

    def _req(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self.client._request(method, path, body) if body is not None else self.client._request(method, path)
        except Exception as exc:  # network / mod errors are reported, never crash the agent
            return {"ok": False, "error": str(exc)}

    def key(self, key: str, action: str = "tap", hold_ms: int | None = None) -> bool:
        body: dict[str, Any] = {"key": key, "action": action}
        if hold_ms is not None:
            body["hold_ms"] = hold_ms
        return _ok(self._req("POST", "/api/input/key", body))

    def get_state(self) -> dict[str, Any]:
        try:
            st = self.client.get_state(peek=True)
        except TypeError:
            st = self.client.get_state()
        except Exception:
            return {}
        return st if isinstance(st, dict) else {}

    def remember_pickup(self, state: dict[str, Any]) -> None:
        """A last_pickup spot was already harvested: remember it as depleted, never as a target."""
        lp = state.get("last_pickup")
        if isinstance(lp, dict) and is_foliage_pickup(lp):
            xyz = _xyz(lp.get("position"))
            if xyz:
                key = (round(xyz[0]), round(xyz[1]), str(lp.get("time")))
                if key not in self._seen_pickups:
                    self._seen_pickups.add(key)
                    self.depleted.mark(xyz, reason=f"already picked {lp.get('item')}")

    # ---- equip ----------------------------------------------------------
    def _call_equip(self, path: str, item: str) -> dict[str, Any]:
        """Call the C++ equip-hand hook, preferring PioneerClient.equip_hand()."""
        fn = getattr(self.client, "equip_hand", None)
        if path == EQUIP_HAND_PATHS[0] and callable(fn):
            try:
                resp = fn(item)
            except Exception as exc:  # network / mod errors are reported, never crash the agent
                return {"ok": False, "error": str(exc)}
            return resp if isinstance(resp, dict) else {"ok": False, "error": "unexpected response"}
        return self._req("POST", path, {"item": item})

    def _verify_in_hand(self, item: str) -> bool | None:
        """Re-read /api/state and check pioneer.active_equipment holds the item.

        True / False when the hand slot is reported; None when the mod does not report it.
        """
        for _ in range(4):
            st = self.get_state()
            hand = hand_item(st)
            if hand is not None:
                return canonical_item(hand) == item
            self.sleep(POLL_INTERVAL_S)
        return None

    def _try_equip_endpoint(self, item: str) -> bool | None:
        """Use a C++ equip-hand hook if the mod has one. None = hook not available."""
        if self._equip_endpoint_missing:
            return None
        paths = (self._equip_endpoint,) if self._equip_endpoint else EQUIP_HAND_PATHS
        for path in paths:
            resp = self._call_equip(path, item)
            code = resp.get("status_code") if isinstance(resp, dict) else None
            if code == 404 or (isinstance(resp, dict) and "not found" in str(resp.get("error", "")).lower()
                               and not resp.get("ok")):
                continue
            if _ok(resp):
                self._equip_endpoint = path
                return True
            return False
        self._equip_endpoint_missing = True
        return None

    def equip_healing_item(self, item: str, state: dict[str, Any]) -> tuple[bool, str]:
        """Put the healing item into the hand slot using only real game mechanics.

        Returns (confirmed_in_hand, how).
        """
        hand = hand_item(state)
        if hand is not None and canonical_item(hand) == item:
            return True, "already_in_hand"
        res = self._try_equip_endpoint(item)
        if res is True:
            # The hook says it equipped the item: confirm with /api/state
            # (pioneer.active_equipment) before any Left Click, so we never swing a weapon.
            verified = self._verify_in_hand(item)
            if verified is False:
                return False, "equip_hand_endpoint_not_confirmed_in_hand"
            if verified is True:
                return True, "equip_hand_endpoint_verified"
            return True, "equip_hand_endpoint"
        if res is False:
            return False, "equip_hand_endpoint_failed"
        # No hook: only mouse-wheel cycling can change hand equipment, and only if the
        # hand contents are reported so we can verify what we landed on.
        if hand is None:
            return False, "no_equip_hook_and_hand_not_reported"
        for direction in ("MouseScrollDown", "MouseScrollUp"):
            for _ in range(MAX_SCROLL_STEPS):
                self.key(direction, "tap")
                self.sleep(0.2)
                h = hand_item(self.get_state())
                if h is not None and canonical_item(h) == item:
                    return True, f"scroll:{direction}"
        return False, "scroll_did_not_find_item"

    def restore_hand(self, danger: bool) -> str:
        if danger:
            # Keys 1-0 are Build Gun hotbar shortcuts (they open a build hologram), never weapon
            # slots: get the Xeno-Zapper back through the hand-slot hook instead.
            res = self._try_equip_endpoint("Xeno-Zapper")
            if res is True:
                return "xeno_zapper"
            return "xeno_zapper_not_confirmed"
        self.key("H", "tap")      # holster
        return "holstered"

    # ---- eat ------------------------------------------------------------
    def eat_one(self, item: str, state: dict[str, Any], danger: bool) -> dict[str, Any]:
        before_hp, _ = hp_of(state)
        before_count = healing_inventory(state).get(item, 0)
        result: dict[str, Any] = {"item": item, "ate": False, "hp_before": before_hp}
        if before_count <= 0:
            result["reason"] = f"no {item} in inventory"
            return result
        equipped, how = self.equip_healing_item(item, state)
        result["equip"] = how
        if not equipped and not self.allow_unverified_click:
            result["reason"] = ("cannot confirm the healing item is in the hand slot; not pressing "
                                "Left Click (needs /api/physical/equip_hand in the C++ mod)")
            return result
        self.key("LeftMouseButton", "tap", hold_ms=150)
        self.sleep(self.eat_animation_s)
        waited = 0.0
        after = self.get_state() or state
        while True:
            after_hp, _ = hp_of(after)
            after_count = healing_inventory(after).get(item, 0)
            if after_hp > before_hp + 0.5 or after_count < before_count:
                break
            if waited >= self.verify_timeout_s:
                break
            self.sleep(POLL_INTERVAL_S)
            waited += POLL_INTERVAL_S
            after = self.get_state() or after
        result.update({"hp_after": after_hp, "count_before": before_count, "count_after": after_count})
        result["ate"] = after_hp > before_hp + 0.5 or after_count < before_count
        if not result["ate"]:
            result["reason"] = "HP and item count did not change after eating"
        result["state"] = after
        return result

    def execute_physical_eat(
        self,
        state: dict[str, Any],
        context: dict[str, Any] | None = None,
        *,
        plan: HealPlan | None = None,
    ) -> dict[str, Any]:
        """Eat planned healing items physically. Returns a report dict."""
        plan = plan or plan_heal_or_forage(state, context, known_bushes=self.known_bushes)
        report: dict[str, Any] = {"action": "eat", "eaten": [], "attempts": [], "ok": False}
        if plan.action != "eat" or not plan.eats:
            report["reason"] = f"nothing to eat ({plan.action}: {plan.reason})"
            return report
        danger = plan.in_danger
        cur = state
        goal = plan.goal_hp
        for item in plan.eats:
            hp, _ = hp_of(cur)
            if hp >= goal:
                break
            r = self.eat_one(item, cur, danger)
            after = r.pop("state", None)
            report["attempts"].append(r)
            if not r["ate"]:
                report["reason"] = r.get("reason", "eat failed")
                break
            report["eaten"].append(item)
            self.say(f"[heal] ate {item}: HP {r['hp_before']:.0f} -> {r.get('hp_after', 0):.0f}")
            cur = after or self.get_state() or cur
        if report["attempts"]:
            report["hand_after"] = self.restore_hand(danger or in_danger(cur, context))
        report["ok"] = bool(report["eaten"])
        report["hp_after"], _ = hp_of(cur)
        report["state"] = cur
        return report

    # ---- forage ---------------------------------------------------------
    def execute_forage(
        self,
        state: dict[str, Any],
        target: ForageSpot,
        *,
        max_walk_polls: int = 40,
    ) -> dict[str, Any]:
        """Walk to a forage spot, pick it with E / interact, verify a healing item was gained."""
        report: dict[str, Any] = {"action": "forage", "target": target.id, "item": target.item, "ok": False}
        before = healing_inventory(state)
        try:
            mv = self.client.move(target.x, target.y, target.z, acceptance_radius=150.0)
        except Exception as exc:
            mv = {"ok": False, "error": str(exc)}
        if not _ok(mv):
            report["reason"] = f"move failed: {mv.get('error') if isinstance(mv, dict) else mv}"
            return report
        cur = state
        for _ in range(max_walk_polls):
            self.sleep(0.5)
            cur = self.get_state() or cur
            gained = healing_inventory(cur)
            if any(gained.get(k, 0) > before.get(k, 0) for k in FORAGE_ITEMS):
                report.update({"ok": True, "picked_by": "opportunistic_pickup", "state": cur})
                self.remember_pickup(cur)
                return report
            pos = position_of(cur)
            if pos and math.dist(pos, (target.x, target.y, target.z)) <= PICKUP_REACH_CM:
                break
            status = str((cur.get("movement") or {}).get("status") or "")
            if status in ("stuck", "arrived", "idle") and pos and math.dist(pos, (target.x, target.y, target.z)) > PICKUP_REACH_CM:
                if status == "stuck":
                    report["reason"] = "walk to bush got stuck"
                    return report
                break
        # Look at it and press E (use), then try the interact endpoint for item pickups.
        try:
            self.client.look(target.x, target.y, target.z)
        except Exception:
            pass
        self.key("E", "tap", hold_ms=200)
        self.sleep(0.6)
        cur = self.get_state() or cur
        gained = healing_inventory(cur)
        if not any(gained.get(k, 0) > before.get(k, 0) for k in FORAGE_ITEMS):
            body: dict[str, Any] = {}
            if target.source not in ("known", "last_pickup") and not target.id.startswith(("remembered_", "last_pickup")):
                body["target_id"] = target.id
            self._req("POST", "/api/physical/interact", body)
            self.sleep(0.4)
            cur = self.get_state() or cur
            gained = healing_inventory(cur)
        ok = any(gained.get(k, 0) > before.get(k, 0) for k in FORAGE_ITEMS)
        report["ok"] = ok
        if not ok:
            report["reason"] = "no healing item gained at the forage spot"
        report["state"] = cur
        return report

    # ---- one full tick --------------------------------------------------
    def heal_tick(
        self,
        state: dict[str, Any],
        context: dict[str, Any] | None = None,
        *,
        danger_zones: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Plan and run one heal/forage step. Safe to call every agent tick."""
        self.remember_pickup(state)
        plan = plan_heal_or_forage(state, context, known_bushes=self.known_bushes, danger_zones=danger_zones)
        out: dict[str, Any] = {"plan": plan.to_dict()}
        if plan.action == "eat":
            out["result"] = self.execute_physical_eat(state, context, plan=plan)
        elif plan.action == "forage" and plan.forage_target is not None:
            forage = self.execute_forage(state, plan.forage_target)
            out["result"] = forage
            if forage.get("ok"):
                out["eat_after_forage"] = self.execute_physical_eat(forage.get("state") or state, context)
        return out


# ---------------------------------------------------------------------------
# Walk pickup: tap E while moving (Sora: "spam E when walking through bushes")
# ---------------------------------------------------------------------------

WALK_E_TAP_INTERVAL_S = 0.35   # foliage pickup repeat interval in the game is ~0.5 s
WALK_E_HOLD_MS = 120


def is_moving(state: dict[str, Any]) -> bool:
    mv = state.get("movement") if isinstance(state.get("movement"), dict) else {}
    status = str(mv.get("status") or "").lower()
    return bool(mv.get("has_target")) and status in ("moving", "walking", "running", "detour", "navigating")


def should_tap_e_while_walking(
    state: dict[str, Any],
    context: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Tap E on the move only while walking: not mining, not in combat, not in a UI/menu,
    not paused, not eating, and not dead. Returns (allowed, reason)."""
    ctx = context or {}
    if is_dead(state):
        return False, "dead"
    if state.get("autopilot_paused") or ctx.get("autopilot_paused"):
        return False, "autopilot paused"
    if state.get("is_mining") or ctx.get("is_mining"):
        return False, "mining (E is held for the chisel)"
    if state.get("build_gun_equipped") or ctx.get("build_gun_equipped"):
        return False, "build gun equipped"
    for k in ("ui_open", "menu_open", "in_menu", "inventory_open", "in_ui"):
        if state.get(k) or ctx.get(k) or _pioneer(state).get(k):
            return False, "UI/menu open"
    if ctx.get("eating") or state.get("eating"):
        return False, "eating"
    if in_danger(state, ctx):
        return False, "in combat / retreating"
    if not is_moving(state):
        return False, "not walking"
    if state.get("opportunistic_pickup") is False:
        return False, "opportunistic pickup disabled"
    return True, "walking"


class WalkPickupTapper:
    """Call tap_tick(state) once per agent travel tick; taps E at most every interval."""

    def __init__(
        self,
        client: Any,
        *,
        interval_s: float = WALK_E_TAP_INTERVAL_S,
        hold_ms: int = WALK_E_HOLD_MS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.interval_s = interval_s
        self.hold_ms = hold_ms
        self.clock = clock
        self.last_tap: float | None = None
        self.taps = 0
        self.last_reason = ""

    def tap_tick(self, state: dict[str, Any], context: dict[str, Any] | None = None) -> bool:
        ok, reason = should_tap_e_while_walking(state, context)
        self.last_reason = reason
        if not ok:
            return False
        now = self.clock()
        if self.last_tap is not None and now - self.last_tap < self.interval_s:
            self.last_reason = "tap interval not elapsed"
            return False
        self.last_tap = now
        try:
            resp = self.client._request("POST", "/api/input/key",
                                        {"key": "E", "action": "tap", "hold_ms": self.hold_ms})
        except Exception:
            return False
        if not _ok(resp):
            return False
        self.taps += 1
        return True


# ---------------------------------------------------------------------------
# Low-HP berry / nut hunt (Sora: do not stand still waiting for passive regen)
# ---------------------------------------------------------------------------

HUNT_LABEL = "Survive: hunt and eat berries/nuts"
HUNT_DONE_HP = SAFE_HP                 # resume the previous task once HP >= this
SWEEP_RADII_CM: tuple[float, ...] = (1200.0, 2400.0, 3600.0)
SWEEP_DIRECTIONS = 8
SWEEP_LEG_TIMEOUT_S = 25.0
SWEEP_ARRIVE_CM = 350.0


def needs_berry_hunt(state: dict[str, Any], context: dict[str, Any] | None = None,
                     *,
                     hunt_below_hp: float = HUNT_DONE_HP) -> bool:
    """Low HP, alive, and nothing healing carried -> go hunt berries/nuts."""
    if is_dead(state):
        return False
    hp, max_hp = hp_of(state)
    if hp >= min(hunt_below_hp, max_hp):
        return False
    return sum(healing_inventory(state).values()) == 0


def sweep_points(
    origin: tuple[float, float, float],
    danger_circles: list[tuple[float, float, float]] | None = None,
    radii: tuple[float, ...] = SWEEP_RADII_CM,
    directions: int = SWEEP_DIRECTIONS,
) -> list[tuple[float, float, float]]:
    """Ring sweep around the origin, skipping points inside danger circles."""
    circles = danger_circles or []
    pts: list[tuple[float, float, float]] = []
    for ring, r in enumerate(radii):
        offset = (math.pi / directions) * (ring % 2)  # stagger alternate rings
        for i in range(directions):
            a = offset + 2.0 * math.pi * i / directions
            x = origin[0] + r * math.cos(a)
            y = origin[1] + r * math.sin(a)
            if any(math.hypot(x - cx, y - cy) <= cr for cx, cy, cr in circles):
                continue
            pts.append((x, y, origin[2]))
    return pts


DEPLETED_RADIUS_CM = 700.0     # a harvested bush / foliage patch and its immediate neighbours
EMPTY_TICKS_LIMIT = 3          # arrived + E taps with nothing new -> depleted, move on

FOLIAGE_WORDS = ("leaf", "leaves", "wood", "mycelia", "petal", "flower")


def is_foliage_pickup(lp: dict[str, Any]) -> bool:
    """True if a last_pickup entry is a berry/nut/agaric or any foliage (leaves, wood, ...)."""
    if canonical_item(lp.get("item")) in FORAGE_ITEMS:
        return True
    kind = str(lp.get("kind") or "").lower()
    item = str(lp.get("item") or "").lower()
    return kind in ("berry", "foliage") or any(w in item for w in FOLIAGE_WORDS)


def collectible_counts(state: dict[str, Any]) -> dict[str, int]:
    """Inventory counts of everything picked from bushes/foliage (healing items + leaves/wood...)."""
    out: dict[str, int] = {}
    for stack in _pioneer(state).get("inventory") or []:
        if not isinstance(stack, dict):
            continue
        name = str(stack.get("item") or stack.get("class") or "")
        canon = canonical_item(name) or canonical_item(stack.get("class"))
        low = (name + " " + str(stack.get("class") or "")).lower()
        if canon in FORAGE_ITEMS or any(w in low for w in FOLIAGE_WORDS):
            key = canon or name
            try:
                out[key] = out.get(key, 0) + int(stack.get("amount", 0))
            except (TypeError, ValueError):
                pass
    return out


class DepletedSpots:
    """Spots already harvested or found empty this session (berries, nuts, agaric, leaves...)."""

    def __init__(self, radius_cm: float = DEPLETED_RADIUS_CM) -> None:
        self.radius_cm = radius_cm
        self.spots: list[dict[str, Any]] = []

    def mark(self, xyz: tuple[float, float, float], reason: str = "") -> bool:
        if self.is_depleted(xyz):
            return False
        self.spots.append({"x": xyz[0], "y": xyz[1], "z": xyz[2], "reason": reason})
        return True

    def is_depleted(self, xyz: tuple[float, float, float]) -> bool:
        return any(math.hypot(xyz[0] - d["x"], xyz[1] - d["y"]) <= self.radius_cm for d in self.spots)


class BerryHunter:
    """Active berry/nut hunt while HP is low and no healing items are carried.

    Each tick: if a healing item was picked up, try to eat it physically; otherwise
    walk to the nearest known safe bush, or sweep rings around where the hunt began
    while tapping E, so berries/nuts/foliage get picked up on the move. Never stands
    still waiting for passive regen. Uses only grounded move + real E taps.
    """

    def __init__(self, client: Any, *, healer: "ForageHealer | None" = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.client = client
        self.healer = healer or ForageHealer(client)
        self.clock = clock
        self.active = False
        self.origin: tuple[float, float, float] | None = None
        self.points: list[tuple[float, float, float]] = []
        self.idx = 0
        self.leg_started: float | None = None
        self.leg_target: tuple[float, float, float] | None = None
        self.visited: list[tuple[float, float, float]] = []
        self.log: list[str] = []
        self.leg_kind = ""
        self.arrived_counts: dict[str, int] | None = None
        self.empty_ticks = 0
        self.widen = 0

    def _say(self, msg: str) -> None:
        self.log.append(msg)

    def _move(self, pt: tuple[float, float, float]) -> bool:
        try:
            return _ok(self.client.move(pt[0], pt[1], pt[2], acceptance_radius=200.0))
        except Exception:
            return False

    def _tap_e(self) -> None:
        self.healer.key("E", "tap", hold_ms=WALK_E_HOLD_MS)

    def start(self, state: dict[str, Any], danger_zones: list[dict[str, Any]] | None = None) -> None:
        self.active = True
        self.origin = position_of(state)
        circles = _danger_circles(state, danger_zones)
        self.points = sweep_points(self.origin, circles) if self.origin else []
        self.idx = 0
        self.leg_started = None
        self.leg_target = None
        self.leg_kind = ""
        self.arrived_counts = None
        self.empty_ticks = 0
        self._say(f"[hunt] start: {len(self.points)} sweep points")

    def stop(self) -> None:
        if self.active:
            self._say("[hunt] stop")
        self.active = False
        self.leg_target = None

    def tick(
        self,
        state: dict[str, Any],
        context: dict[str, Any] | None = None,
        *,
        known_bushes: list[dict[str, Any]] | None = None,
        danger_zones: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run one hunt tick. report['done'] is True when HP is back to safe."""
        hp, max_hp = hp_of(state)
        report: dict[str, Any] = {"objective": HUNT_LABEL, "hp": hp, "done": False}
        if is_dead(state):
            self.stop()
            report.update(done=True, status="dead")
            return report
        if hp >= min(HUNT_DONE_HP, max_hp):
            self.stop()
            report.update(done=True, status="healed")
            return report
        if in_danger(state, context):
            # Combat / retreat owns movement while a hostile is on him.
            report.update(status="paused_danger")
            return report

        self.healer.remember_pickup(state)
        inv = healing_inventory(state)
        if sum(inv.values()) > 0:
            eat = self.healer.execute_physical_eat(state, context)
            report["eat"] = {k: v for k, v in eat.items() if k != "state"}
            if eat.get("ok"):
                report.update(status="ate")
                after_hp, _ = hp_of(eat.get("state") or state)
                report["hp"] = after_hp
                if after_hp >= min(HUNT_DONE_HP, max_hp):
                    self.stop()
                    report["done"] = True
                return report
            # Carrying healing items but cannot eat yet (no hand-equip hook): keep hunting
            # is pointless for eating, but walking on still beats standing still.
            report["status"] = "carrying_cannot_eat"

        if not self.active or self.origin is None:
            self.start(state, danger_zones)

        depleted = self.healer.depleted
        bushes = list(known_bushes or []) + self.healer.known_bushes
        target = select_forage_target(state, bushes, danger_zones, depleted=depleted)
        pos = position_of(state)
        counts = collectible_counts(state)

        # Still working the current leg?
        if self.leg_target is not None:
            goal = self.leg_target
            arrived = pos is not None and math.dist(pos, goal) <= SWEEP_ARRIVE_CM
            now = self.clock()
            timed_out = self.leg_started is not None and now - self.leg_started > SWEEP_LEG_TIMEOUT_S
            mv = str((state.get("movement") or {}).get("status") or "")
            advance = False
            if arrived:
                self._tap_e()
                if self.arrived_counts is None:
                    self.arrived_counts = dict(counts)
                    self.empty_ticks = 0
                elif any(counts.get(k, 0) > self.arrived_counts.get(k, 0) for k in counts):
                    # Something new was picked here: keep working this spot a bit longer.
                    self.arrived_counts = dict(counts)
                    self.empty_ticks = 0
                else:
                    self.empty_ticks += 1
                if self.empty_ticks >= EMPTY_TICKS_LIMIT:
                    depleted.mark(goal, reason=f"{self.empty_ticks} empty E ticks at {self.leg_kind}")
                    self._say(f"[hunt] depleted {self.leg_kind} after {self.empty_ticks} empty ticks; moving on")
                    report["depleted"] = {"x": goal[0], "y": goal[1], "z": goal[2]}
                    advance = True
            elif timed_out or mv == "stuck":
                advance = True
            if not advance:
                self._tap_e()
                report.setdefault("status", "hunting")
                report["leg"] = self.leg_kind
                report["goal"] = {"x": goal[0], "y": goal[1], "z": goal[2]}
                report["empty_ticks"] = self.empty_ticks
                return report
            self.visited.append(goal)
            if self.leg_kind.startswith("sweep"):
                self.idx += 1
            self.leg_target = None
            self.arrived_counts = None
            self.empty_ticks = 0
            target = select_forage_target(state, bushes, danger_zones, depleted=depleted)

        # Choose the next fresh leg: nearest non-depleted known bush, else next outward sweep point.
        goal = None
        kind = ""
        if target is not None:
            goal = (target.x, target.y, target.z)
            kind = f"bush:{target.item}"
        else:
            circles = _danger_circles(state, danger_zones)
            for _widen in range(4):
                if not self.points:
                    break
                for _ in range(len(self.points)):
                    if self.idx >= len(self.points):
                        break
                    cand = self.points[self.idx]
                    if depleted.is_depleted(cand):
                        self.idx += 1
                        continue
                    goal = cand
                    kind = f"sweep:{self.idx}"
                    break
                if goal is not None:
                    break
                # Widen the sweep outward from the current position.
                self.origin = pos or self.origin
                self.widen += 1
                self.points = sweep_points(self.origin, circles,
                                           radii=tuple(r + 2400.0 * self.widen for r in SWEEP_RADII_CM))
                self.idx = 0
        if goal is None:
            report.setdefault("status", "no_safe_sweep_points")
            return report
        self._move(goal)
        self.leg_target = goal
        self.leg_kind = kind
        self.leg_started = self.clock()
        self.arrived_counts = None
        self.empty_ticks = 0
        self._tap_e()
        report.setdefault("status", "hunting")
        report["leg"] = kind
        report["goal"] = {"x": goal[0], "y": goal[1], "z": goal[2]}
        return report


# Module-level hooks matching the requested names -------------------------------

def execute_physical_eat(client: Any, state: dict[str, Any], context: dict[str, Any] | None = None,
                         **kwargs: Any) -> dict[str, Any]:
    return ForageHealer(client, **kwargs).execute_physical_eat(state, context)


# ------------------- hard-coded forward cylinder-vision berry priority (Sora)
BERRY_CYLINDER_FORWARD_CM = 1200.0   # how far ahead the forward cylinder reaches
BERRY_CYLINDER_LATERAL_CM = 375.0    # sideways radius of the cylinder (350-400 cm)
BERRY_CYLINDER_VERTICAL_CM = 300.0   # ignore bushes far above / below


def pioneer_forward(state: dict[str, Any]) -> tuple[float, float] | None:
    """Unit forward vector from the pioneer's facing yaw (UE: 0=+X, 90=+Y)."""
    rot = _pioneer(state).get("rotation")
    yaw = rot.get("yaw") if isinstance(rot, dict) else _pioneer(state).get("yaw")
    try:
        r = math.radians(float(yaw))
    except (TypeError, ValueError):
        return None
    return math.cos(r), math.sin(r)


def select_forward_cylinder_berry(
    state: dict[str, Any],
    depleted: "DepletedSpots | None" = None,
) -> ForageSpot | None:
    """Nearest non-depleted Paleberry inside the forward cylinder: 0 < ahead <= 1200 cm,
    sideways <= 375 cm of the facing line. Behind, beside or far berries are ignored."""
    pos, fwd = position_of(state), pioneer_forward(state)
    if pos is None or fwd is None:
        return None
    best: ForageSpot | None = None
    for s in collect_forage_spots(state):
        if s.item != "Paleberry" or abs(s.z - pos[2]) > BERRY_CYLINDER_VERTICAL_CM:
            continue
        if depleted is not None and depleted.is_depleted((s.x, s.y, s.z)):
            continue
        dx, dy = s.x - pos[0], s.y - pos[1]
        ahead = dx * fwd[0] + dy * fwd[1]
        lateral = abs(dx * fwd[1] - dy * fwd[0])
        if not (0.0 < ahead <= BERRY_CYLINDER_FORWARD_CM and lateral <= BERRY_CYLINDER_LATERAL_CM):
            continue
        if best is None or s.distance < best.distance:
            best = s
    return best
