"""Mock of the Pioneer Autopilot mod HTTP API for testing the physical agent without the game.

Simulates an early-game world with real human-like physical rules:
- Grounded movement (no teleporting) + opportunistic in-path pickup state.
- In-range mining (<= 350cm), workbench crafting (<= 400cm), HUB interaction (<= 500cm),
  and Build Gun hologram placement / dismantling (<= 2500cm) with real material costs & refunds.
"""

from __future__ import annotations

import json
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

RECIPES: dict[str, dict[str, Any]] = {
    "Recipe_IngotIron_C": {"inputs": {"Iron Ore": 1}, "outputs": {"Iron Ingot": 1}},
    "Recipe_IngotCopper_C": {"inputs": {"Copper Ore": 1}, "outputs": {"Copper Ingot": 1}},
    "Recipe_IronPlate_C": {"inputs": {"Iron Ingot": 3}, "outputs": {"Iron Plate": 2}},
    "Recipe_IronRod_C": {"inputs": {"Iron Ingot": 1}, "outputs": {"Iron Rod": 1}},
    "Recipe_Screw_C": {"inputs": {"Iron Rod": 1}, "outputs": {"Screw": 4}},
    "Recipe_Wire_C": {"inputs": {"Copper Ingot": 1}, "outputs": {"Wire": 2}},
    "Recipe_Cable_C": {"inputs": {"Wire": 2}, "outputs": {"Cable": 1}},
    "Recipe_Concrete_C": {"inputs": {"Limestone": 3}, "outputs": {"Concrete": 1}},
}

BUILDINGS: dict[str, dict[str, int]] = {
    "Recipe_ConstructorMk1_C": {"Iron Plate": 2, "Iron Rod": 4},
    "Recipe_WorkBench_C": {"Iron Plate": 3, "Iron Rod": 3},
    "Recipe_TradingPost_C": {"HUB Parts": 1},
}

PHYSICAL_MINE_RANGE_CM = 350.0
PHYSICAL_INTERACT_RANGE_CM = 350.0
PHYSICAL_WORKBENCH_RANGE_CM = 400.0
PHYSICAL_HUB_RANGE_CM = 500.0
PHYSICAL_BUILD_GUN_RANGE_CM = 2500.0
PHYSICAL_MACHINE_RANGE_CM = 500.0


class MockWorld:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.pos = {"x": 0.0, "y": 0.0, "z": 0.0}
        self.look_target: dict[str, float] | None = None
        self.inventory: dict[str, int] = {}
        self.paused = False
        self.pause_reason = ""
        self.opportunistic_pickup = True
        self.last_pickup: dict[str, Any] | None = None
        self.build_gun_equipped = False
        self.is_mining = False
        self.mining_node_id = ""
        self.onboarding_step = "completed"
        self.move_target: dict[str, float] | None = None
        self.move_acceptance = 200.0
        self.move_status = "idle"
        self.commands: list[dict[str, Any]] = []
        self.next_cmd = 1
        self.chat: list[str] = []
        self.nodes = [
            {"id": "Node_Iron_1", "resource": "Iron Ore", "position": {"x": 1500.0, "y": 0.0, "z": 0.0}, "purity": "normal"},
            {"id": "Node_Copper_1", "resource": "Copper Ore", "position": {"x": 0.0, "y": 2500.0, "z": 0.0}, "purity": "pure"},
            {"id": "Node_Limestone_1", "resource": "Limestone", "position": {"x": -2000.0, "y": 0.0, "z": 0.0}, "purity": "impure"},
        ]
        # Default world has HUB (which includes built-in Craft Bench) at (-200, -200, 0)
        self.buildings: list[dict[str, Any]] = [
            {"id": "Build_TradingPost_1", "type": "Build_TradingPost_C", "position": {"x": -200.0, "y": -200.0, "z": 0.0}},
        ]
        self.milestones = {
            "Base Building": {"Iron Plate": 10, "Iron Rod": 10},
            "Logistics": {"Iron Plate": 20, "Iron Rod": 20, "Wire": 10},
        }
        self.completed: list[str] = []
        self.active: str | None = None
        self.paid: dict[str, int] = {}
        self.speed_per_poll = 800.0  # cm the pioneer walks between state polls
        self.conveyors: list[dict[str, Any]] = []
        self.wires: list[dict[str, Any]] = []
        self.no_cost_mode: bool = False
        self.world_pickups: list[dict[str, Any]] = []  # optional berries/foliage for tests

    # ------------------------------------------------------------- simulation
    def _find_hub(self) -> dict[str, Any] | None:
        for b in self.buildings:
            if "tradingpost" in str(b.get("type", "")).lower():
                return b
        return None

    def _find_nearest_workbench(self) -> dict[str, Any] | None:
        benches = [
            b for b in self.buildings
            if any(tok in str(b.get("type", "")).lower() for tok in ("workbench", "tradingpost", "workshop"))
        ]
        if not benches:
            return None
        best = min(benches, key=lambda b: self.dist_to(b["position"]))
        return {"id": best["id"], "position": dict(best["position"]), "distance": self.dist_to(best["position"])}

    def tick_movement(self) -> None:
        if self.paused or not self.move_target:
            return
        dx = self.move_target["x"] - self.pos["x"]
        dy = self.move_target["y"] - self.pos["y"]
        dist = math.hypot(dx, dy)
        if dist <= self.move_acceptance:
            self.move_target = None
            self.move_status = "arrived"
            return
        step = min(self.speed_per_poll, dist)
        self.pos["x"] += dx / dist * step
        self.pos["y"] += dy / dist * step
        self.move_status = "moving"

        # Opportunistic pickup strictly along immediate path (<= 280cm, zero detours)
        if self.opportunistic_pickup and self.world_pickups:
            for p in list(self.world_pickups):
                if self.dist_to(p["position"]) <= 280.0:
                    self.world_pickups.remove(p)
                    self.add(p["item"], int(p.get("amount", 1)))
                    self.last_pickup = {
                        "item": p["item"],
                        "kind": p.get("kind", "berry"),
                        "amount": int(p.get("amount", 1)),
                        "time": 1.0,
                        "position": dict(p["position"]),
                    }
                    break

    def dist_to(self, p: dict[str, float]) -> float:
        return math.dist((self.pos["x"], self.pos["y"], self.pos["z"]), (p["x"], p["y"], p["z"]))

    def add(self, item: str, n: int) -> None:
        self.inventory[item] = self.inventory.get(item, 0) + n

    def queue_chat_command(self, text: str, sender: str = "Sora") -> None:
        text = text.strip()
        if text.lower().startswith("/ai"):
            text = text[3:].strip()
        low = text.lower()
        if low == "pause":
            self.paused, self.pause_reason = True, "/ai pause"
            return
        if low == "resume":
            self.paused, self.pause_reason = False, ""
            return
        if low == "stop":
            self.paused, self.pause_reason = True, "/ai stop"
            self.move_target, self.move_status = None, "cancelled"
            return
        self.commands.append({"id": self.next_cmd, "sender": sender, "text": text or "status"})
        self.next_cmd += 1

    def remaining_cost(self) -> list[dict[str, Any]]:
        if not self.active:
            return []
        out = []
        for item, amount in self.milestones[self.active].items():
            left = amount - self.paid.get(item, 0)
            if left > 0:
                out.append({"item": item, "class": item, "amount": left})
        return out

    def state(self, peek: bool = False) -> dict[str, Any]:
        self.tick_movement()
        if peek:
            cmds = [dict(c) for c in self.commands]
        else:
            cmds, self.commands = self.commands, []
        hub = self._find_hub()
        wb = self._find_nearest_workbench()
        return {
            "ok": True,
            "autopilot_paused": self.paused,
            "pause_reason": self.pause_reason,
            "opportunistic_pickup": self.opportunistic_pickup,
            "last_pickup": dict(self.last_pickup) if self.last_pickup else None,
            "has_hub": hub is not None,
            "hub_position": dict(hub["position"]) if hub else None,
            "nearest_workbench": wb,
            "build_gun_equipped": self.build_gun_equipped,
            "is_mining": self.is_mining,
            "mining_node_id": self.mining_node_id,
            "onboarding_step": self.onboarding_step,
            "movement": {
                "status": "paused" if self.paused and self.move_target else self.move_status,
                "has_target": self.move_target is not None,
                **({"target": self.move_target} if self.move_target else {}),
            },
            "pioneer": {
                "present": True,
                "position": dict(self.pos),
                "rotation": {"pitch": 0.0, "yaw": 0.0, "roll": 0.0},
                "health": 100.0,
                "max_health": 100.0,
                "inventory": [{"item": k, "class": k, "amount": v} for k, v in self.inventory.items() if v > 0],
            },
            "resource_nodes": [
                {**n, "resource_class": n["resource"], "distance": self.dist_to(n["position"]), "occupied": bool(n.get("occupied", False))}
                for n in self.nodes
            ],
            "buildings": [{**b, "distance": self.dist_to(b["position"]), "yaw": b.get("yaw", 0.0)} for b in self.buildings],
            "hub": {
                "placed": hub is not None,
                "active_milestone": self.active,
                "remaining_cost": self.remaining_cost(),
                "paid_off": bool(self.active) and not self.remaining_cost(),
                "available_milestones": [
                    {"name": name, "class": name, "tier": i, "cost": [{"item": k, "amount": v} for k, v in cost.items()]}
                    for i, (name, cost) in enumerate(self.milestones.items()) if name not in self.completed
                ],
            },
            "space_elevator": {"phase_index": 0, "remaining_cost": []},
            "mam": {"ongoing": None, "completed": [], "research_tree_count": 0},
            "available_recipes": list(RECIPES) + list(BUILDINGS),
            "commands": cmds,
        }

    # ---------------------------------------------------------------- actions
    def _find_build_cost(self, recipe: str) -> dict[str, int] | None:
        clean = recipe.removesuffix("_C").lower().replace(" ", "")
        for k, cost in BUILDINGS.items():
            if clean == k.removesuffix("_C").lower() or clean in k.lower():
                return cost
        return None

    def handle(self, method: str, path: str, body: dict[str, Any],
               query: dict[str, list[str]] | None = None) -> tuple[int, dict[str, Any]]:
        query = query or {}
        with self.lock:
            if method == "GET" and path == "/api/health":
                return 200, {
                    "ok": True,
                    "data": {
                        "mod": "PioneerAutopilot",
                        "version": "2.1.0-physical",
                        "world_loaded": True,
                        "autopilot_paused": self.paused,
                        "opportunistic_pickup": self.opportunistic_pickup,
                    },
                }
            if method == "GET" and path == "/api/state":
                peek = any(v.lower() in ("1", "true", "yes") for v in query.get("peek", []))
                return 200, self.state(peek=peek)
            if method == "POST" and path == "/api/chat":
                msg = str(body.get("message", ""))
                if not msg:
                    return 400, {"ok": False, "error": "Missing message"}
                self.chat.append(msg)
                return 200, {"ok": True, "message": "Posted chat message"}
            if method == "POST" and path == "/api/command":
                self.queue_chat_command(str(body.get("command", "")), str(body.get("sender", "CLI")))
                return 200, {"ok": True, "message": "Command queued"}
            if method == "POST" and path == "/api/autopilot":
                action = str(body.get("action", "status"))
                if "opportunistic_pickup" in body:
                    self.opportunistic_pickup = bool(body["opportunistic_pickup"])
                if action == "pause":
                    self.paused, self.pause_reason = True, "api"
                    self.is_mining = False
                elif action == "resume":
                    self.paused, self.pause_reason = False, ""
                elif action in ("stop", "cancel"):
                    self.move_target, self.move_status = None, "cancelled"
                    self.is_mining = False
                    if action == "stop":
                        self.paused = True
                return 200, {
                    "ok": True,
                    "data": {
                        "autopilot_paused": self.paused,
                        "opportunistic_pickup": self.opportunistic_pickup,
                        "movement": self.move_status,
                    },
                }

            if method == "POST" and path == "/api/physical/look":
                if "x" in body and "y" in body:
                    self.look_target = {"x": float(body["x"]), "y": float(body["y"]), "z": float(body.get("z", 0.0))}
                    return 200, {"ok": True, "message": "Aiming camera toward target", "data": {"target": self.look_target}}
                return 400, {"ok": False, "error": "Provide x, y, z or target_id"}

            if (path.startswith("/api/action/") or path.startswith("/api/physical/") or path.startswith("/api/build/")) and self.paused:
                return 409, {"ok": False, "error": "Autopilot is paused"}

            if method == "POST" and path == "/api/action/move":
                self.move_target = {"x": float(body["x"]), "y": float(body["y"]), "z": float(body.get("z", 0))}
                self.move_acceptance = max(50.0, float(body.get("acceptance_radius", 200.0)))
                self.move_status = "moving"
                return 200, {"ok": True, "message": "Walking toward target", "data": {"target": self.move_target}}

            if method == "POST" and path in ("/api/physical/mine", "/api/action/mine"):
                node = None
                for n in self.nodes:
                    if body.get("node_id") and n["id"] == body["node_id"]:
                        node = n
                    elif body.get("resource") and str(body["resource"]).lower() in n["resource"].lower():
                        node = n
                if node is None and not body.get("node_id") and not body.get("resource"):
                    node = min(self.nodes, key=lambda n: self.dist_to(n["position"]))
                if node is None:
                    return 404, {"ok": False, "error": "No matching resource node found"}
                d = self.dist_to(node["position"])
                if d > PHYSICAL_MINE_RANGE_CM:
                    return 200, {
                        "ok": True,
                        "message": "Node is out of physical mining reach (<= 350cm); walk closer first",
                        "data": {"needs_move": True, "node_id": node["id"], "position": dict(node["position"]), "distance": d},
                    }
                amount = int(body.get("amount", body.get("count", 1)))
                self.add(node["resource"], amount)
                return 200, {
                    "ok": True,
                    "message": f"Physically mining {node['resource']} in-world",
                    "data": {"needs_move": False, "gained": amount, "node_id": node["id"], "mining": False},
                }

            if method == "POST" and path == "/api/physical/interact":
                tid = str(body.get("target_id") or "")
                for p in list(self.world_pickups):
                    if not tid or p.get("id") == tid:
                        d = self.dist_to(p["position"])
                        if d > PHYSICAL_INTERACT_RANGE_CM:
                            return 200, {"ok": True, "message": "Target out of reach", "data": {"needs_move": True, "position": dict(p["position"]), "distance": d}}
                        self.world_pickups.remove(p)
                        self.add(p["item"], int(p.get("amount", 1)))
                        return 200, {"ok": True, "message": f"Picked up {p['item']}", "data": {"needs_move": False}}
                return 404, {"ok": False, "error": "No matching useable actor found"}

            if method == "POST" and path in ("/api/physical/craft", "/api/action/craft"):
                wb = self._find_nearest_workbench()
                if not wb:
                    return 409, {"ok": False, "error": "No Craft Bench placed yet"}
                if wb["distance"] > PHYSICAL_WORKBENCH_RANGE_CM:
                    return 200, {
                        "ok": True,
                        "message": "Craft Bench is out of reach (<= 400cm); walk to it first",
                        "data": {"needs_move": True, "nearest_workbench": wb, "position": wb["position"], "distance": wb["distance"]},
                    }
                name = str(body.get("recipe", ""))
                count = int(body.get("count", 1))
                clean = name.removesuffix("_C").lower()
                recipe = None
                for key, r in RECIPES.items():
                    if key.removesuffix("_C").lower() == clean or clean in key.lower() or any(clean == p.lower() for p in r["outputs"]):
                        recipe, name = r, key
                        break
                if recipe is None:
                    return 404, {"ok": False, "error": f"Recipe not available: {name}"}
                for item, n in recipe["inputs"].items():
                    if self.inventory.get(item, 0) < n * count:
                        return 409, {"ok": False, "error": f"Missing {item}"}
                for item, n in recipe["inputs"].items():
                    self.inventory[item] -= n * count
                for item, n in recipe["outputs"].items():
                    self.add(item, n * count)
                return 200, {"ok": True, "message": f"Crafted {count}x {name} at workbench", "data": {"needs_move": False, "workbench_id": wb["id"]}}

            if method == "POST" and path in ("/api/physical/dismantle", "/api/action/dismantle"):
                bid = body.get("building_id")
                btype = str(body.get("type", "")).lower()
                for b in list(self.buildings):
                    if (bid and b["id"] == bid) or (not bid and btype and btype.replace(" ", "") in b["type"].lower()):
                        d = self.dist_to(b["position"])
                        if d > PHYSICAL_BUILD_GUN_RANGE_CM:
                            return 200, {
                                "ok": True,
                                "message": "Building is out of Build Gun reach (<= 2500cm); walk closer first",
                                "data": {"needs_move": True, "building_id": b["id"], "position": dict(b["position"]), "distance": d},
                            }
                        self.build_gun_equipped = True
                        self.buildings.remove(b)
                        if not self.no_cost_mode:
                            cost = b.get("_cost") or self._find_build_cost(b["type"].replace("Build_", "Recipe_"))
                            if cost:
                                for item, n in cost.items():
                                    self.add(item, n)
                        return 200, {"ok": True, "message": f"Dismantled {b['type']} with Build Gun", "data": {"id": b["id"], "needs_move": False}}
                return 404, {"ok": False, "error": "Building not found"}

            if method == "POST" and path in ("/api/physical/hub", "/api/action/milestone"):
                hub = self._find_hub()
                if not hub:
                    return 409, {"ok": False, "error": "HUB is not placed yet"}
                d = self.dist_to(hub["position"])
                if d > PHYSICAL_HUB_RANGE_CM:
                    return 200, {
                        "ok": True,
                        "message": "HUB is out of reach (<= 500cm); walk to the HUB first",
                        "data": {"needs_move": True, "hub_position": dict(hub["position"]), "position": dict(hub["position"]), "distance": d},
                    }
                action = str(body.get("action", "")).lower()
                if action == "select":
                    name = str(body.get("name", ""))
                    match = next((m for m in self.milestones if m.lower() == name.lower() and m not in self.completed), None)
                    if not match:
                        return 404, {"ok": False, "error": f"Milestone not available: {name}"}
                    self.active, self.paid = match, {}
                    return 200, {"ok": True, "message": f"Selected milestone {match} at HUB"}
                if not self.active:
                    return 409, {"ok": False, "error": "No active milestone selected"}
                if action == "pay":
                    paid_any = False
                    for c in self.remaining_cost():
                        have = self.inventory.get(c["item"], 0)
                        pay = min(have, c["amount"])
                        if pay > 0:
                            self.inventory[c["item"]] -= pay
                            self.paid[c["item"]] = self.paid.get(c["item"], 0) + pay
                            paid_any = True
                    if not paid_any:
                        return 409, {"ok": False, "error": "No items for the active milestone are in the inventory"}
                    return 200, {"ok": True, "message": f"Paid items into {self.active} at HUB",
                                 "data": {"paid_off": not self.remaining_cost(), "needs_move": False}}
                if action == "launch":
                    if self.remaining_cost():
                        return 409, {"ok": False, "error": "Active milestone is not fully paid off"}
                    done = self.active
                    self.completed.append(done)
                    self.active, self.paid = None, {}
                    return 200, {"ok": True, "message": f"Launched milestone {done} from HUB"}
                return 400, {"ok": False, "error": "Unknown HUB action"}

            if method == "GET" and path == "/api/recipes":
                from agent.factory_planner import BASELINE_BUILDABLES, BASELINE_RECIPES
                prod = [
                    {
                        "class": r.recipe_class,
                        "name": r.name,
                        "duration": r.duration,
                        "inputs": [{"item": k, "amount": v} for k, v in r.inputs.items()],
                        "outputs": [{"item": k, "amount": v} for k, v in r.outputs.items()],
                        "produced_in": [f"Build_{r.machine}Mk1"],
                    }
                    for r in BASELINE_RECIPES.values()
                ]
                bld = [
                    {
                        "class": b.recipe_class,
                        "name": b.name,
                        "buildable_class": b.recipe_class.replace("Recipe_", "Build_"),
                        "ingredients": [{"item": k, "amount": v} for k, v in b.build_cost.items()],
                        "power_consumption": max(0.0, b.power_mw),
                        "power_production": max(0.0, -b.power_mw),
                    }
                    for b in BASELINE_BUILDABLES.values()
                ]
                return 200, {"ok": True, "message": f"{len(prod)} production recipes, {len(bld)} build recipes",
                             "data": {"production_recipes": prod, "build_recipes": bld, "no_cost_mode": self.no_cost_mode}}

            if method == "GET" and path == "/api/world/nodes":
                rad = float((query.get("radius") or ["50000"])[0])
                res_filter = (query.get("resource") or [""])[0].lower()
                unocc = (query.get("unoccupied_only") or [""])[0].lower() in ("1", "true")
                px, py, pz = self.pos["x"], self.pos["y"], self.pos["z"]
                out_nodes = []
                for n in self.nodes:
                    np = n["position"]
                    d = math.dist((px, py, pz), (np["x"], np["y"], np["z"]))
                    if rad > 0 and d > rad:
                        continue
                    if unocc and n.get("occupied", False):
                        continue
                    if res_filter and res_filter not in n["resource"].lower():
                        continue
                    out_nodes.append({
                        "id": n["id"],
                        "resource": n["resource"],
                        "resource_class": "Desc_" + n["resource"].replace(" ", ""),
                        "purity": n.get("purity", "normal"),
                        "extract_multiplier": 1,
                        "occupied": bool(n.get("occupied", False)),
                        "position": dict(np),
                        "distance": round(d, 1),
                    })
                out_nodes.sort(key=lambda x: x["distance"])
                return 200, {"ok": True, "message": f"Found {len(out_nodes)} resource nodes",
                             "data": {"nodes": out_nodes, "pioneer_position": dict(self.pos)}}

            if method == "GET" and path == "/api/factory/layout":
                rad = float((query.get("radius") or ["30000"])[0])
                cx = float((query.get("x") or [str(self.pos["x"])])[0])
                cy = float((query.get("y") or [str(self.pos["y"])])[0])
                cz = float((query.get("z") or [str(self.pos["z"])])[0])
                out_b = []
                for b in self.buildings:
                    pos = b["position"]
                    if rad > 0 and math.dist((cx, cy, cz), (pos["x"], pos["y"], pos["z"])) > rad:
                        continue
                    out_b.append(b)
                return 200, {"ok": True, "message": f"Found {len(out_b)} buildables",
                             "data": {"buildables": out_b, "center": {"x": cx, "y": cy, "z": cz}, "radius": rad}}

            if method == "POST" and path in ("/api/physical/build", "/api/build/place", "/api/action/build"):
                recipe = str(body.get("recipe") or body.get("type") or "")
                if not recipe:
                    return 400, {"ok": False, "error": "Missing recipe"}
                x = float(body.get("x", self.pos["x"] + 250.0))
                y = float(body.get("y", self.pos["y"]))
                z = float(body.get("z", self.pos["z"]))
                yaw = float(body.get("yaw", 0.0))
                if body.get("snap_to_grid"):
                    x = round(x / 800.0) * 800.0
                    y = round(y / 800.0) * 800.0
                node_id = body.get("resource_node_id")
                if node_id:
                    for n in self.nodes:
                        if n["id"] == node_id:
                            x, y, z = n["position"]["x"], n["position"]["y"], n["position"]["z"]
                            break
                target_pos = {"x": x, "y": y, "z": z}
                d = self.dist_to(target_pos)
                if d > PHYSICAL_BUILD_GUN_RANGE_CM:
                    return 200, {
                        "ok": True,
                        "message": "Build target is out of Build Gun reach (<= 2500cm); walk closer first",
                        "data": {"needs_move": True, "position": target_pos, "distance": d},
                    }
                cost = self._find_build_cost(recipe)
                if cost and not self.no_cost_mode:
                    for item, n in cost.items():
                        if self.inventory.get(item, 0) < n:
                            return 409, {"ok": False, "error": f"Missing {item}"}
                    if not body.get("preview_only"):  # preview only aims the hologram; no cost deducted
                        for item, n in cost.items():
                            self.inventory[item] -= n
                self.build_gun_equipped = True
                if body.get("preview_only"):
                    return 200, {"ok": True, "message": f"Aiming Build Gun hologram for {recipe}",
                                 "data": {"preview": True, "build_gun_equipped": True, "position": target_pos}}
                if node_id:
                    for n in self.nodes:
                        if n["id"] == node_id:
                            n["occupied"] = True
                            break
                bid = f"Build_{recipe}_{len(self.buildings) + 1}"
                bclass = recipe.replace("Recipe_", "Build_")
                if not bclass.startswith("Build_"):
                    bclass = f"Build_{bclass}"
                entry = {
                    "id": bid,
                    "class": bclass,
                    "type": bclass,
                    "position": target_pos,
                    "rotation": {"pitch": 0.0, "yaw": yaw, "roll": 0.0},
                    "bounds_origin": target_pos,
                    "bounds_extent": {"x": 400.0, "y": 400.0, "z": 200.0},
                    "has_power": False,
                    "is_producing": False,
                    "recipe": "",
                    "recipe_class": "",
                    "_cost": dict(cost) if cost else None,
                    "factory_connections": [
                        {"name": "Input0", "direction": "input", "connected": False, "connected_to": "", "position": {"x": x - 200, "y": y, "z": z}},
                        {"name": "Output0", "direction": "output", "connected": False, "connected_to": "", "position": {"x": x + 200, "y": y, "z": z}},
                    ],
                    "power_connections": [
                        {"name": "PowerConn0", "connected": False, "circuit_id": -1, "num_connections": 0, "max_connections": 4 if "PowerPole" in recipe else 1, "free_connections": 4 if "PowerPole" in recipe else 1, "position": {"x": x, "y": y, "z": z + 300}},
                    ],
                }
                self.buildings.append(entry)
                return 200, {"ok": True, "message": f"Placed {entry['class']} with Build Gun", "data": entry}

            if method == "POST" and path == "/api/build/recipe":
                bid = str(body.get("building_id") or "")
                rec = str(body.get("recipe") or "")
                for b in self.buildings:
                    if b["id"] == bid:
                        d = self.dist_to(b["position"])
                        if d > PHYSICAL_MACHINE_RANGE_CM:
                            return 200, {
                                "ok": True,
                                "message": "Machine is out of reach (<= 500cm); walk to it first",
                                "data": {"needs_move": True, "building_id": bid, "position": dict(b["position"]), "distance": d},
                            }
                        b["recipe"] = rec
                        b["recipe_class"] = rec
                        return 200, {"ok": True, "message": f"Set recipe {rec} on {bid}",
                                     "data": {"building_id": bid, "recipe": rec, "recipe_class": rec, "needs_move": False}}
                return 404, {"ok": False, "error": f"Manufacturer not found: {bid}"}

            if method == "POST" and path in ("/api/physical/conveyor", "/api/build/conveyor"):
                fid = str(body.get("from_building_id") or "")
                tid = str(body.get("to_building_id") or "")
                by_id = {b["id"]: b for b in self.buildings}
                if fid not in by_id or tid not in by_id:
                    return 404, {"ok": False, "error": f"Buildable not found (from={fid}, to={tid})"}
                fp, tp = by_id[fid]["position"], by_id[tid]["position"]
                mid = {"x": (fp["x"] + tp["x"]) * 0.5, "y": (fp["y"] + tp["y"]) * 0.5, "z": (fp["z"] + tp["z"]) * 0.5}
                d = self.dist_to(mid)
                if d > PHYSICAL_BUILD_GUN_RANGE_CM:
                    return 200, {"ok": True, "message": "Conveyor site out of Build Gun reach", "data": {"needs_move": True, "position": mid, "distance": d}}
                self.build_gun_equipped = True
                cid = f"Build_ConveyorBelt_{len(self.conveyors) + 1}"
                self.conveyors.append({"id": cid, "from": fid, "to": tid, "recipe": body.get("recipe", "Recipe_ConveyorBeltMk1")})
                return 200, {"ok": True, "message": f"Connected {fid} -> {tid} with Build Gun",
                             "data": {"id": cid, "class": "Build_ConveyorBeltMk1", "from_building_id": fid, "to_building_id": tid}}

            if method == "POST" and path in ("/api/physical/wire", "/api/build/wire"):
                fid = str(body.get("from_building_id") or "")
                tid = str(body.get("to_building_id") or "")
                by_id = {b["id"]: b for b in self.buildings}
                if fid not in by_id or tid not in by_id:
                    return 404, {"ok": False, "error": f"Buildable not found (from={fid}, to={tid})"}
                fp, tp = by_id[fid]["position"], by_id[tid]["position"]
                mid = {"x": (fp["x"] + tp["x"]) * 0.5, "y": (fp["y"] + tp["y"]) * 0.5, "z": (fp["z"] + tp["z"]) * 0.5}
                d = self.dist_to(mid)
                if d > PHYSICAL_BUILD_GUN_RANGE_CM:
                    return 200, {"ok": True, "message": "Wire site out of Build Gun reach", "data": {"needs_move": True, "position": mid, "distance": d}}
                self.build_gun_equipped = True
                wid = f"Build_PowerLine_{len(self.wires) + 1}"
                self.wires.append({"id": wid, "from": fid, "to": tid})
                by_id[fid]["has_power"] = True
                by_id[tid]["has_power"] = True
                return 200, {"ok": True, "message": f"Wired {fid} <-> {tid} with Build Gun",
                             "data": {"id": wid, "class": "Build_PowerLine", "from_building_id": fid, "to_building_id": tid, "circuit_id": 1}}

            return 404, {"ok": False, "error": f"No route {method} {path}"}


def make_handler(world: MockWorld) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length == 0:
                return {}
            try:
                return json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return {}

        def _send(self, code: int, data: dict[str, Any]) -> None:
            payload = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            self._send(*world.handle("GET", parts.path, {}, parse_qs(parts.query)))

        def do_POST(self) -> None:
            parts = urlsplit(self.path)
            self._send(*world.handle("POST", parts.path, self._body(), parse_qs(parts.query)))

    return Handler


class MockServer:
    def __init__(self, host: str = "127.0.0.1", port: int = 8090) -> None:
        self.world = MockWorld()
        self.httpd = ThreadingHTTPServer((host, port), make_handler(self.world))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "MockServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Mock Pioneer Autopilot mod server")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()
    server = MockServer(port=args.port).start()
    print(f"Mock mod server on {server.url}. Type '/ai <command>' to simulate chat, Ctrl+C to quit.")
    try:
        while True:
            line = input("> ")
            with server.world.lock:
                server.world.queue_chat_command(line)
    except (KeyboardInterrupt, EOFError):
        server.stop()
