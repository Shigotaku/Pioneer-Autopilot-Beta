"""HealthAgent: top-of-stack orchestrator managing health, detail selection, and top-level directives.

Sits above Planner (Builder), ScoutAgent, and DefenderAgent:
  1. Monitors pioneer HP, healing consumables (Paleberry, Beryl Nut, Bacon Agaric, Medicinal Inhaler),
     and recent damage/status.
  2. Curates/filters only the details that matter to pass down to the lower agents (no noisy state dumps).
  3. Issues the first top-level directive each tick: priority override (heal / retreat) or green-light
     (proceed) for the Builder, Scout, and Defender below it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent.chat_port import ChatPort
from agent.client import PioneerClient
from agent.shared_memory import SharedMemory

HEALING_ITEMS: tuple[tuple[str, float], ...] = (
    ("Medicinal Inhaler", 100.0),
    ("Bacon Agaric", 20.0),
    ("Paleberry", 10.0),
    ("Beryl Nut", 5.0),
)


@dataclass
class TopDirective:
    mode: str  # "proceed" | "heal" | "retreat"
    curated_details: dict[str, Any] = field(default_factory=dict)
    item_used: str | None = None
    hp_ratio: float = 1.0
    reason: str = ""


@dataclass
class HealthAgent:
    client: PioneerClient
    memory: SharedMemory
    chat_port: ChatPort = field(default_factory=ChatPort)
    heal_threshold_ratio: float = 0.65
    critical_hp_ratio: float = 0.35
    low_berry_threshold: int = 2
    last_hp: float | None = None

    def available_consumables(self, state: dict[str, Any]) -> dict[str, int]:
        inv: dict[str, int] = {}
        for stack in (state.get("pioneer") or {}).get("inventory") or []:
            item = str(stack.get("item") or "")
            amt = int(stack.get("amount", 0))
            if amt > 0 and any(item.lower() == h.lower() for h, _ in HEALING_ITEMS):
                inv[item] = inv.get(item, 0) + amt
        return inv

    def choose_consumable(self, consumables: dict[str, int], missing_hp: float) -> str | None:
        if missing_hp <= 25.0:
            for name in ("Paleberry", "Beryl Nut", "Bacon Agaric", "Medicinal Inhaler"):
                if consumables.get(name, 0) > 0:
                    return name
        for name, _ in HEALING_ITEMS:
            if consumables.get(name, 0) > 0:
                return name
        return None

    def curate_details(self, state: dict[str, Any], consumables: dict[str, int]) -> dict[str, Any]:
        """Select only the high-signal details that matter for Builder, Scout, and Defender."""
        pioneer = state.get("pioneer") or {}
        hp = float(pioneer.get("health", self.memory.pioneer_health))
        max_hp = max(1.0, float(pioneer.get("max_health", self.memory.pioneer_max_health)))
        total_edibles = sum(consumables.values())
        return {
            "hp_ratio": round(hp / max_hp, 3),
            "low_berries": total_edibles < self.low_berry_threshold,
            "edible_count": total_edibles,
            "has_hub": bool(state.get("has_hub", (state.get("hub") or {}).get("placed", True))),
            "onboarding_step": str(state.get("onboarding_step") or "unknown"),
            "next_tech_goal": self.memory.tech_tree.next_recommended_goal(),
            "threat_count": len(self.memory.threat_zones),
            "opportunistic_pickup": bool(state.get("opportunistic_pickup", True)),
        }

    def issue_directive(self, state: dict[str, Any]) -> TopDirective:
        """Top-of-stack tick: curate details, evaluate health/berries, and issue directive to lower agents."""
        pioneer = state.get("pioneer") or {}
        hp = float(pioneer.get("health", self.memory.pioneer_health))
        max_hp = max(1.0, float(pioneer.get("max_health", self.memory.pioneer_max_health)))
        hp_ratio = hp / max_hp
        missing_hp = max(0.0, max_hp - hp)

        took_damage = self.last_hp is not None and hp < self.last_hp
        self.last_hp = hp

        consumables = self.available_consumables(state)
        curated = self.curate_details(state, consumables)

        if curated["low_berries"]:
            self.chat_port.propose("health", "low berries, grab Paleberries along path", kind="info")

        if hp_ratio <= self.heal_threshold_ratio:
            chosen = self.choose_consumable(consumables, missing_hp)
            if chosen:
                self.chat_port.propose(
                    "health",
                    f"low HP ({hp_ratio * 100:.0f}%), eating {chosen}",
                    kind="directive",
                )
                try:
                    self.client.interact(target_id=chosen)
                except Exception:
                    pass
                return TopDirective(
                    mode="heal",
                    curated_details=curated,
                    item_used=chosen,
                    hp_ratio=hp_ratio,
                    reason=f"HP at {hp:.0f}/{max_hp:.0f}; using {chosen}",
                )

            if hp_ratio <= self.critical_hp_ratio:
                self.chat_port.propose(
                    "health",
                    f"not possible: HP critical ({hp_ratio * 100:.0f}%) with no healing items, retreat requested",
                    kind="retreat",
                )
                return TopDirective(
                    mode="retreat",
                    curated_details=curated,
                    hp_ratio=hp_ratio,
                    reason=f"Critical HP ({hp:.0f}/{max_hp:.0f}) and no consumables",
                )

        if took_damage:
            self.chat_port.propose("health", f"took damage, HP now {hp:.0f}/{max_hp:.0f}", kind="alert")

        return TopDirective(
            mode="proceed",
            curated_details=curated,
            hp_ratio=hp_ratio,
            reason="healthy; lower agents cleared to proceed",
        )

    # Alias for callers expecting evaluate()
    evaluate = issue_directive
