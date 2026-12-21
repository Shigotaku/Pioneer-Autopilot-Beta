"""HUB / onboarding objective reader, dependency graph and decision log for Pioneer Autopilot.

Real game data this module reads (verified against PAWorldBridge.cpp::GetState and live
GET http://127.0.0.1:8090/api/state on Dec 19, 2026):
  onboarding_step : str   AFGTutorialIntroManager::GetCurrentOnboardingStep()->GetName(),
                          or "completed" when GetIsTutorialCompleted(), "intro" when no step, "unknown".
  has_hub         : bool  a placed AFGBuildableTradingPost exists
  hub.placed      : bool
  hub.active_milestone / active_milestone_class : AFGSchematicManager::GetActiveSchematic()
  hub.remaining_cost : [{item, class, amount}]  AFGSchematicManager::GetRemainingCostFor(Active)
  hub.paid_off    : bool  AFGSchematicManager::IsSchematicPaidOff(Active)
  hub.available_milestones : [{name, class, tier, cost}] EST_Milestone schematics
  space_elevator.remaining_cost : [{item, remaining, total}]
  pioneer.inventory, available_recipes

Onboarding step assets found in FactoryGame-Windows.utoc (Satisfactory 1.2), in legacy
EIntroTutorialSteps order (FGTutorialIntroManager.h):
  OS_PlanetFall        ITS_INTRO          cinematic; nothing to do
  OS_Landed            ITS_INTRO          landing; nothing to do
  OS_DismantleDropPod  ITS_DISMANTLE_POD  Build Gun dismantle the drop pod -> HUB Parts
  OS_EquipXenoZapper   ITS_STUN_SPEAR     equip the Xeno-Zapper (no equip route in the mod API)
  OS_PickupIronOre     ITS_IRON_ORE       hand-mine Iron Ore at a reachable Iron node
  OS_BuildHub          ITS_HUB            place the HUB with the Build Gun (HUB Parts)
  OS_HubUpgrade1..6    ITS_HUB_LVL*       HUB terminal: select / pay / launch milestone
  OS_OnboardingComplete ITS_DONE          milestones
Live observation: onboarding_step "OS_EquipXenoZapper", has_hub false, inventory already holds the
Xeno-Zapper, and hub.active_milestone "Base Building" (Concrete 200, Iron Plate 100, Iron Rod 100)
is already set before the HUB exists.

Priority rules (goal stack for autonomous planning, highest first):
  P0 survival: HealthAgent heal/retreat and Defender run before planning (unchanged, in step()).
  P1 Sora's explicit commands (unchanged).
  P2 onboarding objectives while the HUB is not placed / onboarding not complete.
  P3 active HUB milestone: launch if paid off, else gather its remaining costs (dependency order),
     and pay at the HUB terminal when carrying needed items.
  P4 select the next available milestone (lowest tier).
  P5 Space Elevator phase costs.
  P6 general resource gathering LAST, free choice ordered Iron > Copper > Limestone (last resort).
  Objectives (P2-P5) therefore always rank above plain resource gathering (P6).

Dependency graph for milestone ingredients (hand crafting chains):
  Concrete    <- 3 Limestone
  Iron Plate  <- 3 Iron Ingot <- 3 Iron Ore      (2 plates per craft; ratio handled by planner)
  Iron Rod    <- 1 Iron Ingot <- 1 Iron Ore
  Screw       <- 1 Iron Rod   <- Iron Ore
  Wire        <- 1 Copper Ingot <- 1 Copper Ore
  Cable       <- 2 Wire       <- Copper Ore
Objective ingredients are ordered by the raw ore they come from: Iron first, Copper second,
Limestone/Concrete last, so Concrete never jumps ahead of Iron Plate / Iron Rod.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent.ore_access import resource_priority
from agent.mining_config import (
    MAX_ORE_PER_NODE,
    MIN_ORE_PER_NODE,
    STACK_MINED_RESOURCES,
    free_inventory_slots,
    select_ore_target,
)

# Satisfactory's in-game item name -> planner recipe name. The live inventory and HUB costs
# report screws as "Screws" (Desc_IronScrew); the craft chain knows it as "Screw".
ITEM_NAME_ALIASES: dict[str, str] = {
    "Screws": "Screw",
}

# item -> raw ore it ultimately comes from (for objective ingredient ordering)
RAW_SOURCE: dict[str, str] = {
    "Iron Ore": "Iron Ore",
    "Iron Ingot": "Iron Ore",
    "Iron Plate": "Iron Ore",
    "Iron Rod": "Iron Ore",
    "Screw": "Iron Ore",
    "Screws": "Iron Ore",
    "Copper Ore": "Copper Ore",
    "Copper Ingot": "Copper Ore",
    "Wire": "Copper Ore",
    "Cable": "Copper Ore",
    "Limestone": "Limestone",
    "Concrete": "Limestone",
}

# onboarding step -> (description, concrete physical action)
ONBOARDING_ACTIONS: dict[str, tuple[str, str]] = {
    "OS_PlanetFall": ("Planet fall cinematic", "wait"),
    "OS_Landed": ("Landed on the planet", "wait"),
    "OS_DismantleDropPod": ("Dismantle the drop pod", "dismantle_drop_pod"),
    "OS_EquipXenoZapper": ("Equip the Xeno-Zapper", "equip_xeno_zapper"),
    "OS_PickupIronOre": ("Pick up Iron Ore", "mine_iron"),
    "OS_BuildHub": ("Build the HUB", "place_hub"),
    "OS_HubUpgrade1": ("Upgrade the HUB (1)", "hub_milestone"),
    "OS_HubUpgrade2": ("Upgrade the HUB (2)", "hub_milestone"),
    "OS_HubUpgrade3": ("Upgrade the HUB (3)", "hub_milestone"),
    "OS_HubUpgrade4": ("Upgrade the HUB (4)", "hub_milestone"),
    "OS_HubUpgrade5": ("Upgrade the HUB (5)", "hub_milestone"),
    "OS_HubUpgrade6": ("Upgrade the HUB (6)", "hub_milestone"),
    "OS_OnboardingComplete": ("Onboarding complete", "hub_milestone"),
    "completed": ("Tutorial completed", "hub_milestone"),
}

PRIORITY_RULES: tuple[str, ...] = (
    "P0 survival (health/defense) before planning",
    "P1 Sora's explicit commands",
    "P2 onboarding objectives (no HUB / onboarding incomplete)",
    "P3 active HUB milestone (launch / gather costs in dependency order / pay)",
    "P4 select next available milestone",
    "P5 Space Elevator phase costs",
    "P6 general resource gathering (Iron > Copper > Limestone last resort)",
)


def canonical_item(item: str) -> str:
    """Map in-game item names to the planner's names (e.g. "Screws" -> "Screw")."""
    name = str(item or "").strip()
    return ITEM_NAME_ALIASES.get(name, name)


def aligned_gather_target(resource: str, needed_for_objective: int, live_override: int | None = None,
                          state: dict[str, Any] | None = None) -> int:
    """Stack-aligned hand-mining target (100..200, or Sora's live overlay value) from the shared config.

    Non-stack resources are returned unchanged.
    """
    if resource not in STACK_MINED_RESOURCES:
        return int(needed_for_objective)
    free = free_inventory_slots(state) if state is not None else None
    return select_ore_target(resource, needed_for_objective, live_override=live_override, free_slots=free)


def raw_source(item: str) -> str:
    return RAW_SOURCE.get(canonical_item(item), item)


def order_objective_costs(costs: list[dict[str, Any]], amount_key: str = "amount") -> list[dict[str, Any]]:
    """Order remaining objective costs: Iron-derived first, Copper-derived second, Limestone/Concrete last."""
    remaining = [{**c, "item": canonical_item(str(c.get("item", "")))}
                 for c in costs if int(c.get(amount_key, 0)) > 0]
    return sorted(remaining, key=lambda c: resource_priority(raw_source(str(c.get("item", "")))))


@dataclass
class ObjectiveSnapshot:
    onboarding_step: str
    onboarding_action: str
    has_hub: bool
    active_milestone: str | None
    remaining_cost: list[dict[str, Any]]
    paid_off: bool
    available_milestones: list[dict[str, Any]]

    @classmethod
    def from_state(cls, state: dict[str, Any]) -> "ObjectiveSnapshot":
        hub = state.get("hub") or {}
        step = str(state.get("onboarding_step") or "unknown")
        has_hub = bool(state["has_hub"]) if "has_hub" in state else bool(hub.get("placed", True))
        active = hub.get("active_milestone") or None
        return cls(
            onboarding_step=step,
            onboarding_action=ONBOARDING_ACTIONS.get(step, ("unmapped", "unknown"))[1],
            has_hub=has_hub,
            active_milestone=str(active) if active else None,
            remaining_cost=[{**c, "item": canonical_item(str(c.get("item", "")))} if isinstance(c, dict) else c
                            for c in (hub.get("remaining_cost") or [])],
            paid_off=bool(hub.get("paid_off", False)),
            available_milestones=list(hub.get("available_milestones") or []),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "onboarding_step": self.onboarding_step,
            "onboarding_action": self.onboarding_action,
            "has_hub": self.has_hub,
            "active_milestone": self.active_milestone,
            "remaining_cost": self.remaining_cost,
            "paid_off": self.paid_off,
        }


@dataclass
class DecisionLog:
    """Structured rationale for every goal-stack pick."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    limit: int = 500
    _last_key: str = field(default="", repr=False)

    def record(self, rule: str, goal: str, rationale: str, snapshot: ObjectiveSnapshot | None = None,
               **details: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {"rule": rule, "goal": goal, "rationale": rationale}
        if snapshot is not None:
            entry["objectives"] = snapshot.to_dict()
        entry.update(details)
        key = repr((rule, goal, rationale, details.get("node_id")))
        if key != self._last_key:  # don't spam identical consecutive decisions
            self._last_key = key
            self.entries.append(entry)
            if len(self.entries) > self.limit:
                del self.entries[: len(self.entries) - self.limit]
            print("[decision] " + rule + " -> " + goal + " | " + rationale, flush=True)
        return entry
