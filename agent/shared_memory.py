"""Shared world memory and unified live tech tree for Pioneer Autopilot.

Shared across:
  - Builder (Planner)
  - ScoutAgent (world mapping, node discovery, threat sighting)
  - DefenderAgent (hostile creature monitoring, Xeno-Zapper defense, danger-zone routing)
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any


SECTOR_SIZE_CM = 2000.0  # 20 m x 20 m grid cells


@dataclass
class DiscoveredNode:
    node_id: str
    resource: str
    purity: str
    position: dict[str, float]
    occupied: bool = False
    last_seen: float = 0.0


@dataclass
class ThreatZone:
    threat_id: str
    creature_type: str
    position: dict[str, float]
    radius: float = 1200.0
    last_seen: float = 0.0


@dataclass
class TechTreeState:
    unlocked_recipes: set[str] = field(default_factory=set)
    active_milestone: str | None = None
    active_remaining_cost: list[dict[str, Any]] = field(default_factory=list)
    available_milestones: list[dict[str, Any]] = field(default_factory=list)
    completed_milestones: list[str] = field(default_factory=list)
    onboarding_step: str = "unknown"
    has_hub: bool = False

    def next_recommended_goal(self) -> str | None:
        if not self.has_hub:
            return "place_hub"
        if self.active_milestone:
            return self.active_milestone
        if self.available_milestones:
            ordered = sorted(self.available_milestones, key=lambda m: int(m.get("tier", 0)))
            return str(ordered[0].get("name") or ordered[0].get("class") or "")
        return None

    def needed_resources(self) -> list[str]:
        items: list[str] = []
        for entry in self.active_remaining_cost:
            if int(entry.get("amount", 0)) > 0 and entry.get("item"):
                items.append(str(entry["item"]))
        return items


@dataclass
class SharedMemory:
    """Common world state shared by Builder, Scout, and Defender agents."""

    sector_size_cm: float = SECTOR_SIZE_CM
    explored_sectors: set[tuple[int, int]] = field(default_factory=set)
    discovered_nodes: dict[str, DiscoveredNode] = field(default_factory=dict)
    threat_zones: dict[str, ThreatZone] = field(default_factory=dict)
    tech_tree: TechTreeState = field(default_factory=TechTreeState)
    last_pioneer_position: dict[str, float] = field(default_factory=lambda: {"x": 0.0, "y": 0.0, "z": 0.0})
    pioneer_health: float = 100.0
    pioneer_max_health: float = 100.0
    last_update_time: float = 0.0

    def sector_for(self, pos: dict[str, float]) -> tuple[int, int]:
        return (
            int(math.floor(float(pos.get("x", 0.0)) / self.sector_size_cm)),
            int(math.floor(float(pos.get("y", 0.0)) / self.sector_size_cm)),
        )

    def sector_center(self, sector: tuple[int, int], z: float = 0.0) -> dict[str, float]:
        return {
            "x": (sector[0] + 0.5) * self.sector_size_cm,
            "y": (sector[1] + 0.5) * self.sector_size_cm,
            "z": z,
        }

    def mark_explored(self, pos: dict[str, float]) -> tuple[int, int]:
        sec = self.sector_for(pos)
        self.explored_sectors.add(sec)
        return sec

    def record_node(self, node: dict[str, Any], now: float | None = None) -> None:
        nid = str(node.get("id") or "")
        pos = node.get("position")
        if not nid or not isinstance(pos, dict):
            return
        ts = now if now is not None else time.time()
        self.discovered_nodes[nid] = DiscoveredNode(
            node_id=nid,
            resource=str(node.get("resource") or "Unknown"),
            purity=str(node.get("purity") or "normal"),
            position={"x": float(pos.get("x", 0.0)), "y": float(pos.get("y", 0.0)), "z": float(pos.get("z", 0.0))},
            occupied=bool(node.get("occupied", False)),
            last_seen=ts,
        )

    def record_threat(
        self,
        threat_id: str,
        creature_type: str,
        position: dict[str, float],
        *,
        radius: float = 1200.0,
        now: float | None = None,
    ) -> ThreatZone:
        ts = now if now is not None else time.time()
        zone = ThreatZone(
            threat_id=threat_id,
            creature_type=creature_type,
            position={"x": float(position.get("x", 0.0)), "y": float(position.get("y", 0.0)), "z": float(position.get("z", 0.0))},
            radius=float(radius),
            last_seen=ts,
        )
        self.threat_zones[threat_id] = zone
        return zone

    def prune_stale_threats(self, max_age_seconds: float = 180.0, now: float | None = None) -> int:
        ts = now if now is not None else time.time()
        stale = [tid for tid, z in self.threat_zones.items() if (ts - z.last_seen) > max_age_seconds]
        for tid in stale:
            self.threat_zones.pop(tid, None)
        return len(stale)

    def update_from_state(self, state: dict[str, Any], now: float | None = None) -> None:
        ts = now if now is not None else time.time()
        self.last_update_time = ts

        pioneer = state.get("pioneer") or {}
        pos = pioneer.get("position")
        if isinstance(pos, dict) and "x" in pos and "y" in pos:
            self.last_pioneer_position = {
                "x": float(pos.get("x", 0.0)),
                "y": float(pos.get("y", 0.0)),
                "z": float(pos.get("z", 0.0)),
            }
            self.mark_explored(self.last_pioneer_position)
        if "health" in pioneer:
            self.pioneer_health = float(pioneer.get("health", 100.0))
        if "max_health" in pioneer:
            self.pioneer_max_health = float(pioneer.get("max_health", 100.0))

        for n in state.get("resource_nodes") or []:
            self.record_node(n, now=ts)

        # Record any nearby hostiles reported by the mod/state
        for h in state.get("hostiles") or state.get("creatures") or []:
            if isinstance(h, dict) and h.get("position"):
                hid = str(h.get("id") or f"hostile_{len(self.threat_zones) + 1}")
                ctype = str(h.get("type") or h.get("creature_type") or "Hostile")
                self.record_threat(hid, ctype, h["position"], radius=float(h.get("radius", 1200.0)), now=ts)

        # Sync unified live tech tree
        recipes = state.get("available_recipes") or []
        if recipes:
            self.tech_tree.unlocked_recipes = {str(r) for r in recipes}
        hub = state.get("hub") or {}
        prev_active = self.tech_tree.active_milestone
        new_active = hub.get("active_milestone")
        if prev_active and new_active != prev_active and hub.get("paid_off"):
            if prev_active not in self.tech_tree.completed_milestones:
                self.tech_tree.completed_milestones.append(prev_active)
        self.tech_tree.active_milestone = str(new_active) if new_active else None
        self.tech_tree.active_remaining_cost = list(hub.get("remaining_cost") or [])
        self.tech_tree.available_milestones = list(hub.get("available_milestones") or [])
        self.tech_tree.onboarding_step = str(state.get("onboarding_step") or self.tech_tree.onboarding_step)
        if "has_hub" in state:
            self.tech_tree.has_hub = bool(state["has_hub"])
        elif "placed" in hub:
            self.tech_tree.has_hub = bool(hub["placed"])

    def update_from_world_nodes(self, nodes_response: dict[str, Any], now: float | None = None) -> int:
        ts = now if now is not None else time.time()
        data = nodes_response.get("data") or {}
        nodes = data.get("nodes") or []
        for n in nodes:
            self.record_node(n, now=ts)
        return len(nodes)

    def find_nodes_by_resource(self, resource: str, *, unoccupied_only: bool = False) -> list[DiscoveredNode]:
        needle = resource.strip().lower()
        out = [
            n for n in self.discovered_nodes.values()
            if needle in n.resource.lower() and (not unoccupied_only or not n.occupied)
        ]
        px = self.last_pioneer_position["x"]
        py = self.last_pioneer_position["y"]
        pz = self.last_pioneer_position["z"]
        out.sort(key=lambda n: math.dist((px, py, pz), (n.position["x"], n.position["y"], n.position["z"])))
        return out

    def summary(self) -> dict[str, Any]:
        return {
            "explored_sectors": len(self.explored_sectors),
            "discovered_nodes": len(self.discovered_nodes),
            "threat_zones": len(self.threat_zones),
            "active_milestone": self.tech_tree.active_milestone,
            "next_goal": self.tech_tree.next_recommended_goal(),
            "unlocked_recipes": len(self.tech_tree.unlocked_recipes),
        }
