"""ScoutAgent: maps the world, discovers resource nodes, notes threats, and feeds SharedMemory."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from agent.client import PioneerClient
from agent.shared_memory import SharedMemory


@dataclass
class ScoutAgent:
    client: PioneerClient
    memory: SharedMemory
    max_ring: int = 8
    _last_node_scan_time: float = field(default=0.0, repr=False)

    def observe(self, state: dict[str, Any], *, scan_world_nodes: bool = False, now: float | None = None) -> dict[str, Any]:
        """Update SharedMemory with explored sectors, resource nodes, threats, and live tech tree."""
        before_sectors = len(self.memory.explored_sectors)
        before_nodes = len(self.memory.discovered_nodes)
        before_threats = len(self.memory.threat_zones)

        self.memory.update_from_state(state, now=now)

        if scan_world_nodes:
            try:
                resp = self.client.get_world_nodes(radius=50000.0)
                if resp.get("ok"):
                    self.memory.update_from_world_nodes(resp, now=now)
            except Exception:
                pass

        return {
            "new_sectors": len(self.memory.explored_sectors) - before_sectors,
            "new_nodes": len(self.memory.discovered_nodes) - before_nodes,
            "new_threats": len(self.memory.threat_zones) - before_threats,
            "total_sectors": len(self.memory.explored_sectors),
            "total_nodes": len(self.memory.discovered_nodes),
            "total_threats": len(self.memory.threat_zones),
        }

    def is_point_safe(self, pos: dict[str, float], safety_margin_cm: float = 400.0) -> bool:
        px, py = float(pos.get("x", 0.0)), float(pos.get("y", 0.0))
        for zone in self.memory.threat_zones.values():
            zx, zy = zone.position["x"], zone.position["y"]
            if math.hypot(px - zx, py - zy) < (zone.radius + safety_margin_cm):
                return False
        return True

    def next_exploration_waypoint(self, origin: dict[str, float] | None = None) -> dict[str, float] | None:
        """Pick the nearest safe unexplored sector center around the pioneer."""
        pos = origin or self.memory.last_pioneer_position
        cx, cy = self.memory.sector_for(pos)
        z = float(pos.get("z", 0.0))

        for ring in range(1, self.max_ring + 1):
            candidates: list[tuple[float, dict[str, float]]] = []
            for dx in range(-ring, ring + 1):
                for dy in range(-ring, ring + 1):
                    if max(abs(dx), abs(dy)) != ring:
                        continue
                    sec = (cx + dx, cy + dy)
                    if sec in self.memory.explored_sectors:
                        continue
                    center = self.memory.sector_center(sec, z=z)
                    if not self.is_point_safe(center):
                        continue
                    d = math.hypot(center["x"] - float(pos.get("x", 0.0)), center["y"] - float(pos.get("y", 0.0)))
                    candidates.append((d, center))
            if candidates:
                candidates.sort(key=lambda pair: pair[0])
                return candidates[0][1]
        return None

    def locate_resource_for_tech_tree(self, resource: str) -> dict[str, float] | None:
        """Return the position of the closest known unoccupied node for a needed resource, or an exploration waypoint."""
        known = self.memory.find_nodes_by_resource(resource, unoccupied_only=True)
        for node in known:
            if self.is_point_safe(node.position, safety_margin_cm=150.0):
                return dict(node.position)
        return self.next_exploration_waypoint()
