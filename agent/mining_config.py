
"""Shared hand-mining stack configuration for Pioneer Autopilot.

One place for the mining stop rule, read by BOTH the HUB/onboarding objectives planner
(agent/planner.py, agent/objectives.py) and the hand-mining loop, so they never fight
over when to stop.

Sora's rule: hand-mine 100 to 200 ore per node (one or two full stacks of 100), never a
small test count like 12 or 30. The lower bound is strictly 100, never 1. The only way to
use a different number is Sora's live editable on-screen overlay (live_override).
"""

from __future__ import annotations

import math
from typing import Any

ORE_STACK_SIZE = 100
MIN_ORE_PER_NODE = 100  # strictly 100, NEVER 1
MAX_ORE_PER_NODE = 200  # two stacks of 100 (Copper Ore)
# Sora 2026-12-19: Iron Ore cap raised to 250, then doubled to 400 (Sora: "double it to 400"),
# so the early game stocks plenty of iron instead of going back for more; 400 ore is 4 slots of 100.
IRON_ORE_PER_NODE = 400
# Sora 2026-12-19: Limestone before crafting raised from 200 to 600, then to 800 (Sora: "it needs a heck of a
# lot more concrete", then "make it 800"); 800 Limestone is 8 slots of 100 and makes ~266 Concrete at 3:1.
LIMESTONE_PER_NODE = 800

# Satisfactory's starting pioneer inventory is within 18-24 slots; used only when
# /api/state does not report slot counts explicitly.
DEFAULT_INVENTORY_SLOTS = 24

# Hand-mining resources that follow the stack rule.
STACK_MINED_RESOURCES = frozenset({"Iron Ore", "Copper Ore", "Limestone"})
# Early Iron/Copper ramp: stock two stacks unless the inventory can only take one.
EARLY_RAMP_RESOURCES = frozenset({"Iron Ore", "Copper Ore"})

_MAX_SLOT_KEYS = ("max_slots", "inventory_slots", "inventory_size", "slot_count", "num_slots")
_FREE_SLOT_KEYS = ("free_slots", "empty_slots", "inventory_free_slots")


def validate_mining_bounds(min_ore: int = MIN_ORE_PER_NODE, max_ore: int = MAX_ORE_PER_NODE) -> None:
    """Reject any configured lower bound below 100 (a lower bound of 1 would let the agent walk off after one ore)."""
    if int(min_ore) < 100:
        raise ValueError(f"MIN_ORE_PER_NODE must be at least 100 (got {min_ore}); only the live overlay may go lower")
    if int(max_ore) < int(min_ore):
        raise ValueError(f"MAX_ORE_PER_NODE ({max_ore}) must be >= MIN_ORE_PER_NODE ({min_ore})")


validate_mining_bounds()


def _as_positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def max_ore_for(resource: str) -> int:
    """Per-node hand-mining ceiling for a resource (400 for Iron Ore, 800 for Limestone, 200 otherwise)."""
    if resource == "Iron Ore":
        return IRON_ORE_PER_NODE
    if resource == "Limestone":
        return LIMESTONE_PER_NODE
    return MAX_ORE_PER_NODE


def select_ore_target(
    resource: str,
    needed_for_objective: int,
    live_override: int | None = None,
    free_slots: int | None = None,
) -> int:
    """Inventory total of the resource the agent mines toward at a node.

    * If Sora set a live overlay override (live_override > 0), that exact value is used immediately.
    * Otherwise 200 when the objective needs more than one stack (> 100) or for the early
      Iron/Copper ramp, and 100 when one stack is plenty (e.g. Limestone for a small Concrete need).
    * With only one free inventory slot left, one stack (100) is chosen.
    * Default results are always clamped to [100, 200].
    """
    override = _as_positive_int(live_override)
    if override is not None:
        return override
    try:
        needed = int(needed_for_objective or 0)
    except (TypeError, ValueError):
        needed = 0
    ceiling = max_ore_for(resource)
    if free_slots is not None and int(free_slots) <= 1:
        target = MIN_ORE_PER_NODE
    elif needed > ORE_STACK_SIZE:
        target = ceiling
    elif resource in EARLY_RAMP_RESOURCES:
        target = ceiling
    else:
        target = MIN_ORE_PER_NODE
    target = max(MIN_ORE_PER_NODE, min(ceiling, target))
    assert MIN_ORE_PER_NODE <= target <= ceiling
    return target


# ------------------------------------------------------------------ inventory slots
def _containers(state: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(state, dict):
        out.append(state)
        pioneer = state.get("pioneer")
        if isinstance(pioneer, dict):
            out.append(pioneer)
            if isinstance(pioneer.get("inventory"), dict):
                out.append(pioneer["inventory"])
        if isinstance(state.get("inventory"), dict):
            out.append(state["inventory"])
    return out


def _lookup_int(state: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for c in _containers(state):
        for k in keys:
            if k in c and c[k] is not None and not isinstance(c[k], bool):
                try:
                    return int(c[k])
                except (TypeError, ValueError):
                    continue
    return None


def inventory_stacks(state: dict[str, Any]) -> list[dict[str, Any]]:
    pioneer = state.get("pioneer") or {}
    inv = pioneer.get("inventory") if isinstance(pioneer, dict) else None
    if inv is None:
        inv = state.get("inventory")
    if isinstance(inv, dict):
        for k in ("stacks", "items", "slots"):
            if isinstance(inv.get(k), list):
                return [s for s in inv[k] if isinstance(s, dict)]
        return [{"item": k, "amount": v} for k, v in inv.items() if isinstance(v, (int, float))]
    if isinstance(inv, list):
        return [s for s in inv if isinstance(s, dict)]
    return []


def occupied_inventory_slots(state: dict[str, Any]) -> int:
    """Slots in use. /api/state lists one entry per occupied slot; an aggregated ore entry above
    one stack is counted as ceil(amount / 100) slots."""
    used = 0
    for s in inventory_stacks(state):
        amount = int(s.get("amount", 0) or 0)
        if amount <= 0:
            continue
        item = str(s.get("item", ""))
        if item in STACK_MINED_RESOURCES and amount > ORE_STACK_SIZE:
            used += math.ceil(amount / ORE_STACK_SIZE)
        else:
            used += 1
    return used


def inventory_max_slots(state: dict[str, Any]) -> int:
    explicit = _lookup_int(state, _MAX_SLOT_KEYS)
    if explicit is not None and explicit > 0:
        return explicit
    return DEFAULT_INVENTORY_SLOTS


def free_inventory_slots(state: dict[str, Any]) -> int:
    explicit_free = _lookup_int(state, _FREE_SLOT_KEYS)
    if explicit_free is not None:
        return max(0, explicit_free)
    return max(0, inventory_max_slots(state) - occupied_inventory_slots(state))


def remaining_ore_capacity(state: dict[str, Any], resource: str, stack_size: int = ORE_STACK_SIZE) -> int:
    """How many more units of resource fit: partial-stack headroom + empty slots * stack size.

    200 ore takes two slots, so one free slot == 100 ore of capacity.
    """
    stack_size = max(1, int(stack_size or ORE_STACK_SIZE))
    headroom = 0
    for s in inventory_stacks(state):
        if str(s.get("item", "")) != resource:
            continue
        amount = int(s.get("amount", 0) or 0)
        if amount <= 0:
            continue
        rem = amount % stack_size
        if rem:
            headroom += stack_size - rem
    return headroom + free_inventory_slots(state) * stack_size


def inventory_can_accept_ore(state: dict[str, Any], resource: str, stack_size: int = ORE_STACK_SIZE) -> bool:
    """True if at least one more unit of resource fits in the pioneer's inventory."""
    return remaining_ore_capacity(state, resource, stack_size) > 0


def cap_target_to_capacity(target: int, current_amount: int, state: dict[str, Any], resource: str,
                           stack_size: int = ORE_STACK_SIZE) -> int:
    """Never aim past what fits: min(target, current_amount + remaining capacity)."""
    return min(int(target), int(current_amount) + remaining_ore_capacity(state, resource, stack_size))


# ------------------------------------------------------------------ live overlay target
def parse_collection_target(payload: Any) -> dict[str, Any] | None:
    """Normalize a collection-target payload from /api/state or GET /api/collection_target.

    Accepts a bare number or a dict such as {"target": 150, "resource": "Iron Ore",
    "user_edited": true}, optionally wrapped in {"collection_target": ...} or {"data": ...}.
    Returns {"target": int|None, "resource": str|None, "user_edited": bool|None, "source": str}.
    """
    if payload is None or isinstance(payload, bool):
        return None
    if isinstance(payload, (int, float, str)):
        n = _as_positive_int(payload)
        return {"target": n, "resource": None, "user_edited": None, "source": ""} if n else None
    if not isinstance(payload, dict):
        return None
    for wrapper in ("collection_target", "data"):
        inner = payload.get(wrapper)
        if isinstance(inner, (dict, int, float)) and not isinstance(inner, bool):
            parsed = parse_collection_target(inner)
            if parsed:
                if parsed.get("user_edited") is None:
                    for k in ("user_edited", "edited"):
                        if k in payload:
                            parsed["user_edited"] = bool(payload[k])
                if not parsed.get("source") and payload.get("source"):
                    parsed["source"] = str(payload["source"]).lower()
                return parsed
    raw = None
    for k in ("target", "collection_target", "amount", "value"):
        if k in payload:
            raw = payload[k]
            break
    flag = None
    for k in ("user_edited", "edited", "override", "user_override", "edited_by_user"):
        if k in payload:
            flag = bool(payload[k])
            break
    source = str(payload.get("source", "") or "").lower()
    target = _as_positive_int(raw)
    if target is None and flag is None:
        return None
    resource = payload.get("resource")
    return {"target": target, "resource": str(resource) if resource else None,
            "user_edited": flag, "source": source}
