"""Reachable ore-node access scanner for Pioneer Autopilot.

Sora's rules implemented here (Dec 19, 2026):
  * "Not miner placement. It needs to find a place to get the ore."
    Mining never starts with a miner-building step. The mining flow is:
        ping_resource_scanner -> scan_reachable_ore_node -> walk_to_mining_position -> chisel_mine
  * "You didn't say don't find limestone to find iron and copper first."
    Resource priority is hardcoded: Iron Ore (0) > Copper Ore (1) > everything else (2) > Limestone (3, last resort).
    When the caller asks for a SPECIFIC resource (a command, or an objective ingredient such as
    Limestone for Concrete), that resource is honoured; the priority only decides between
    resources when the agent chooses freely (general gathering) or ranks objective ingredients.

Accessibility filters (a node is skipped when any is true):
  * occupied by a miner (occupied: true)
  * remembered as unreachable/blocked (movement reported stuck while walking to it)
  * explicit flags from state: reachable/walkable/accessible == false, blocked == true
  * cliff heuristic: the node sits on a ledge/pit whose vertical gap is large compared with the
    horizontal distance left to it (|dz| > CLIFF_DZ_CM and |dz| > CLIFF_RATIO * horizontal), so a
    grounded pioneer cannot stand next to it.
Ranking among accessible nodes of the chosen resource: clean walkable approach first
(small |dz|), then 3D distance, then purity (pure > normal > impure).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable

# Explicit mining flow. No miner-building step exists here by design.
MINING_GOAL_STACK: tuple[str, ...] = (
    "ping_resource_scanner",
    "scan_reachable_ore_node",
    "walk_to_mining_position",
    "chisel_mine",
)

# Hardcoded free-choice resource priority (lower = earlier).
RESOURCE_PRIORITY: dict[str, int] = {"Iron Ore": 0, "Copper Ore": 1, "Limestone": 3}
DEFAULT_RESOURCE_PRIORITY = 2

PURITY_RANK = {"pure": 0, "normal": 1, "impure": 2}

CLIFF_DZ_CM = 600.0
CLIFF_RATIO = 1.0


def resource_priority(resource: str) -> int:
    return RESOURCE_PRIORITY.get(resource, DEFAULT_RESOURCE_PRIORITY)


def _pos(p: dict[str, Any] | None) -> tuple[float, float, float]:
    p = p or {}
    return float(p.get("x", 0.0)), float(p.get("y", 0.0)), float(p.get("z", 0.0))


def node_distance(node: dict[str, Any], pioneer_pos: dict[str, Any] | None) -> float:
    if node.get("distance") is not None:
        return float(node["distance"])
    return math.dist(_pos(node.get("position")), _pos(pioneer_pos))


def cliff_blocked(node: dict[str, Any], pioneer_pos: dict[str, Any] | None) -> bool:
    if not pioneer_pos or not node.get("position"):
        return False
    px, py, pz = _pos(pioneer_pos)
    nx, ny, nz = _pos(node.get("position"))
    dz = abs(nz - pz)
    horiz = math.hypot(nx - px, ny - py)
    return dz > CLIFF_DZ_CM and dz > CLIFF_RATIO * horiz


@dataclass
class NodeChoice:
    node: dict[str, Any] | None
    resource: str
    reason: str
    rejected: list[dict[str, str]] = field(default_factory=list)
    candidates: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": (self.node or {}).get("id"),
            "resource": self.resource,
            "reason": self.reason,
            "rejected": list(self.rejected),
            "candidates": list(self.candidates),
        }


@dataclass
class OreAccessScanner:
    """Selects reachable, accessible ore nodes and remembers ones that could not be reached."""

    unreachable: dict[str, str] = field(default_factory=dict)

    def mark_unreachable(self, node_id: str, reason: str) -> None:
        if node_id:
            self.unreachable[str(node_id)] = reason

    def clear_unreachable(self, node_id: str | None = None) -> None:
        if node_id is None:
            self.unreachable.clear()
        else:
            self.unreachable.pop(str(node_id), None)

    def reject_reason(self, node: dict[str, Any], pioneer_pos: dict[str, Any] | None) -> str | None:
        nid = str(node.get("id") or "")
        if bool(node.get("occupied", False)):
            return "occupied by a miner"
        if nid in self.unreachable:
            return "remembered unreachable: " + self.unreachable[nid]
        for key in ("reachable", "walkable", "accessible"):
            if key in node and not bool(node.get(key)):
                return key + "=false"
        if bool(node.get("blocked", False)):
            return "blocked=true"
        if cliff_blocked(node, pioneer_pos):
            return "cliff/elevation: no walkable approach"
        return None

    def accessible_nodes(
        self,
        nodes: Iterable[dict[str, Any]],
        resource: str | None,
        pioneer_pos: dict[str, Any] | None,
        rejected: list[dict[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for n in nodes:
            res = str(n.get("resource", ""))
            if resource and resource.lower() not in res.lower():
                continue
            why = self.reject_reason(n, pioneer_pos)
            if why:
                if rejected is not None:
                    rejected.append({"node_id": str(n.get("id")), "resource": res, "reason": why})
                continue
            out.append(n)
        return out

    def rank(self, nodes: list[dict[str, Any]], pioneer_pos: dict[str, Any] | None) -> list[dict[str, Any]]:
        pz = _pos(pioneer_pos)[2] if pioneer_pos else None

        def key(n: dict[str, Any]) -> tuple[float, float, int]:
            dz = abs(_pos(n.get("position"))[2] - pz) if pz is not None else 0.0
            clean = 0.0 if dz <= CLIFF_DZ_CM else 1.0  # prefer a clean, level walkable approach
            return (clean, node_distance(n, pioneer_pos), PURITY_RANK.get(str(n.get("purity", "normal")).lower(), 1))

        return sorted(nodes, key=key)

    def select(
        self,
        state: dict[str, Any],
        resource: str | None = None,
        *,
        extra_nodes: Iterable[dict[str, Any]] | None = None,
    ) -> NodeChoice:
        """Pick the best reachable node.

        resource given  -> only nodes of that resource (objective/command requirement wins).
        resource None   -> free choice using Iron > Copper > other > Limestone (last resort).
        """
        pioneer_pos = (state.get("pioneer") or {}).get("position")
        nodes: list[dict[str, Any]] = list(state.get("resource_nodes") or [])
        seen = {str(n.get("id")) for n in nodes}
        for n in extra_nodes or []:
            if str(n.get("id")) not in seen:
                nodes.append(n)
                seen.add(str(n.get("id")))

        rejected: list[dict[str, str]] = []
        if resource:
            ok = self.rank(self.accessible_nodes(nodes, resource, pioneer_pos, rejected), pioneer_pos)
            if ok:
                return NodeChoice(ok[0], str(ok[0].get("resource", resource)),
                                  "nearest reachable " + resource + " node with a walkable approach",
                                  rejected, [str(n.get("id")) for n in ok])
            return NodeChoice(None, resource, "no reachable, accessible " + resource + " node", rejected, [])

        ok_all = self.accessible_nodes(nodes, None, pioneer_pos, rejected)
        by_res: dict[str, list[dict[str, Any]]] = {}
        for n in ok_all:
            by_res.setdefault(str(n.get("resource", "")), []).append(n)
        for res in sorted(by_res, key=lambda r: (resource_priority(r), r)):
            ranked = self.rank(by_res[res], pioneer_pos)
            label = "last resort" if res == "Limestone" else "priority " + str(resource_priority(res))
            return NodeChoice(ranked[0], res,
                              "free choice: " + res + " (" + label + ") under Iron > Copper > Limestone",
                              rejected, [str(n.get("id")) for n in ranked])
        return NodeChoice(None, "", "no reachable, accessible ore node of any type", rejected, [])

    def preferred_resource_order(self, resources: Iterable[str]) -> list[str]:
        """Order resources by Iron > Copper > other > Limestone (stable for ties)."""
        items = list(dict.fromkeys(resources))
        return sorted(items, key=lambda r: resource_priority(r))
