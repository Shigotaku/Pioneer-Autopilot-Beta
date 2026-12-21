"""Step-by-step autonomous factory builder for Pioneer Autopilot v2.

Executes a designed FacilityBlueprint against the mod HTTP API in strict dependency order:
  1. Foundations
  2. Miners (snapped to resource nodes)
  3. Power Generators & Power Poles
  4. Production Machines + immediately setting their recipe
  5. Storage Containers & Splitters/Mergers
  6. Conveyor Belts
  7. Power Wires

Checks player pause / manual takeover between steps, verifies material requirements
(respecting no-cost mode), retries transient failures, and verifies the finished facility.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from agent.client import PioneerClient
from agent.layout_engine import FacilityBlueprint, PlacedBuilding, validate_blueprint


ROLE_PHASE_ORDER: dict[str, int] = {
    "foundation": 0,
    "miner": 1,
    "generator": 2,
    "power_pole": 3,
    "machine": 4,
    "storage": 5,
    "splitter": 6,
    "merger": 6,
}


@dataclass
class BuildStepRecord:
    phase: str
    plan_id: str
    ok: bool
    actor_id: str | None = None
    error: str | None = None


@dataclass
class BuildResult:
    status: str  # "completed", "paused", "missing_materials", "invalid_blueprint", "failed"
    target_item: str
    target_rate_per_min: float
    placed_ids: dict[str, str] = field(default_factory=dict)
    steps: list[BuildStepRecord] = field(default_factory=list)
    missing_materials: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    verification: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "target_item": self.target_item,
            "target_rate_per_min": self.target_rate_per_min,
            "placed_count": len(self.placed_ids),
            "steps_total": len(self.steps),
            "steps_ok": sum(1 for s in self.steps if s.ok),
            "missing_materials": dict(self.missing_materials),
            "errors": list(self.errors),
            "verification": dict(self.verification),
        }


def check_materials(
    blueprint: FacilityBlueprint,
    inventory: dict[str, int],
    *,
    no_cost_mode: bool = False,
) -> dict[str, int]:
    """Return {item: shortage_amount} for any required material missing from inventory."""
    if no_cost_mode:
        return {}
    missing: dict[str, int] = {}
    for item, needed in blueprint.plan.build_materials.items():
        have = int(inventory.get(item, 0))
        if have < needed:
            missing[item] = needed - have
    return missing


def _inventory_map(state_data: dict[str, Any]) -> dict[str, int]:
    inv: dict[str, int] = {}
    pioneer = state_data.get("pioneer") or {}
    for entry in pioneer.get("inventory") or []:
        name = entry.get("item") or entry.get("name")
        if name:
            inv[str(name)] = inv.get(str(name), 0) + int(entry.get("amount", 0))
    return inv


def _is_paused(client: PioneerClient) -> tuple[bool, str]:
    resp = client.get_state(peek=True)
    if not resp.get("ok"):
        return False, ""
    if resp.get("autopilot_paused"):
        return True, str(resp.get("pause_reason") or "paused")
    data = resp.get("data") or {}
    ap = data.get("autopilot") or {}
    if ap.get("paused"):
        return True, str(ap.get("pause_reason") or "paused")
    return False, ""


class FactoryBuildExecutor:
    def __init__(
        self,
        client: PioneerClient,
        *,
        max_retries: int = 2,
        retry_delay: float = 0.05,
        check_materials_before_build: bool = True,
        announce_in_chat: bool = False,
        on_progress: Callable[[str], None] | None = None,
    ) -> None:
        self.client = client
        self.max_retries = max(1, max_retries)
        self.retry_delay = retry_delay
        self.check_materials_before_build = check_materials_before_build
        self.announce_in_chat = announce_in_chat
        self.on_progress = on_progress
        self.temporary_buildings: list[str] = []

    def _report(self, msg: str) -> None:
        if self.on_progress:
            self.on_progress(msg)
        if self.announce_in_chat:
            try:
                self.client.chat(msg)
            except Exception:
                pass

    def _walk_into_reach(self, pos: dict[str, float], reach_cm: float = 2200.0, max_polls: int = 40) -> bool:
        """Grounded walk into physical Build Gun / machine reach (never teleports)."""
        self.client.move(float(pos["x"]), float(pos["y"]), float(pos.get("z", 0.0)), acceptance_radius=max(150.0, reach_cm - 200.0))
        for _ in range(max_polls):
            state = self.client.get_state(peek=True)
            if state.get("autopilot_paused"):
                return False
            ppos = (state.get("pioneer") or {}).get("position")
            if ppos:
                import math
                dist = math.dist(
                    (float(ppos.get("x", 0.0)), float(ppos.get("y", 0.0)), float(ppos.get("z", 0.0))),
                    (float(pos["x"]), float(pos["y"]), float(pos.get("z", 0.0))),
                )
                if dist <= reach_cm:
                    return True
            mv = (state.get("movement") or {}).get("status", "idle")
            if mv in ("arrived", "idle"):
                return True
            if mv in ("stuck", "cancelled", "paused"):
                return False
            if self.retry_delay > 0.05:
                time.sleep(self.retry_delay)
        return False

    def _call_with_retry(self, fn: Callable[[], dict[str, Any]], *, reach_cm: float = 2200.0) -> dict[str, Any]:
        last: dict[str, Any] = {"ok": False, "error": "no attempt"}
        attempts = 0
        walk_tries = 0
        while attempts < self.max_retries:
            last = fn()
            if last.get("ok"):
                data = last.get("data") or {}
                if data.get("needs_move") and data.get("position") and walk_tries < 4:
                    walk_tries += 1
                    self._walk_into_reach(data["position"], reach_cm=reach_cm)
                    continue
                return last
            attempts += 1
            err = str(last.get("error", ""))
            if "paused" in err.lower() or "missing" in err.lower():
                return last
            if attempts < self.max_retries and self.retry_delay > 0:
                time.sleep(self.retry_delay)
        return last

    def execute(self, blueprint: FacilityBlueprint) -> BuildResult:
        result = BuildResult(
            status="in_progress",
            target_item=blueprint.plan.target_item,
            target_rate_per_min=blueprint.plan.target_rate_per_min,
        )

        # 1. Validate blueprint geometry before touching the world.
        geo_errors = validate_blueprint(blueprint)
        if geo_errors:
            result.status = "invalid_blueprint"
            result.errors.extend(geo_errors)
            return result

        # 2. Check pause state & material requirements.
        state_resp = self.client.get_state(peek=True)
        state_data = (state_resp.get("data") or {}) if state_resp.get("ok") else {}
        ap = state_data.get("autopilot") or {}
        if ap.get("paused"):
            result.status = "paused"
            result.errors.append(f"Autopilot paused before build: {ap.get('pause_reason', '')}")
            return result

        if self.check_materials_before_build:
            recipes_resp = self.client.get_recipes()
            no_cost = bool(((recipes_resp.get("data") or {}).get("no_cost_mode", False))) if recipes_resp.get("ok") else False
            missing = check_materials(blueprint, _inventory_map(state_data), no_cost_mode=no_cost)
            if missing:
                result.status = "missing_materials"
                result.missing_materials = missing
                result.errors.append(f"Missing build materials: {missing}")
                return result

        self._report(
            f"Starting autonomous build for {blueprint.plan.target_item} "
            f"({blueprint.plan.target_rate_per_min:.0f}/min): {len(blueprint.buildings)} buildables, "
            f"{len(blueprint.conveyors)} belts, {len(blueprint.wires)} wires."
        )

        # 3. Order buildings by strict dependency phase.
        ordered_buildings = sorted(
            blueprint.buildings,
            key=lambda b: (ROLE_PHASE_ORDER.get(b.role, 9), b.stage_index, b.plan_id),
        )

        for b in ordered_buildings:
            paused, reason = _is_paused(self.client)
            if paused:
                result.status = "paused"
                result.errors.append(f"Paused during {b.role} placement ({reason})")
                return result

            resp = self._place_building(b)
            if not resp.get("ok"):
                err = str(resp.get("error", "placement failed"))
                result.steps.append(BuildStepRecord(b.role, b.plan_id, False, error=err))
                result.errors.append(f"{b.plan_id}: {err}")
                if "paused" in err.lower():
                    result.status = "paused"
                    return result
                continue

            actor_id = str((resp.get("data") or {}).get("id", b.plan_id))
            result.placed_ids[b.plan_id] = actor_id
            result.steps.append(BuildStepRecord(b.role, b.plan_id, True, actor_id=actor_id))

            # Immediately configure recipe on production machines.
            if b.role == "machine" and b.recipe_to_set:
                rec_resp = self._call_with_retry(
                    lambda aid=actor_id, r=b.recipe_to_set: self.client.build_recipe(aid, r), reach_cm=450.0
                )
                if rec_resp.get("ok"):
                    result.steps.append(BuildStepRecord("recipe", b.plan_id, True, actor_id=actor_id))
                else:
                    err = str(rec_resp.get("error", "set recipe failed"))
                    result.steps.append(BuildStepRecord("recipe", b.plan_id, False, actor_id=actor_id, error=err))
                    result.errors.append(f"{b.plan_id} recipe: {err}")

        # 4. Connect Conveyor Belts.
        for idx, link in enumerate(blueprint.conveyors, start=1):
            paused, reason = _is_paused(self.client)
            if paused:
                result.status = "paused"
                result.errors.append(f"Paused during conveyor placement ({reason})")
                return result

            from_actor = result.placed_ids.get(link.from_id)
            to_actor = result.placed_ids.get(link.to_id)
            step_id = f"conveyor_{idx}"
            if not from_actor or not to_actor:
                err = f"missing endpoint actor for {link.from_id} -> {link.to_id}"
                result.steps.append(BuildStepRecord("conveyor", step_id, False, error=err))
                result.errors.append(err)
                continue

            resp = self._call_with_retry(
                lambda fa=from_actor, ta=to_actor, br=link.belt_recipe: self.client.build_conveyor(fa, ta, recipe=br)
            )
            if resp.get("ok"):
                aid = str((resp.get("data") or {}).get("id", step_id))
                result.steps.append(BuildStepRecord("conveyor", step_id, True, actor_id=aid))
            else:
                err = str(resp.get("error", "conveyor failed"))
                result.steps.append(BuildStepRecord("conveyor", step_id, False, error=err))
                result.errors.append(f"{step_id}: {err}")

        # 5. Connect Power Wires.
        for idx, wire in enumerate(blueprint.wires, start=1):
            paused, reason = _is_paused(self.client)
            if paused:
                result.status = "paused"
                result.errors.append(f"Paused during wiring ({reason})")
                return result

            from_actor = result.placed_ids.get(wire.from_id)
            to_actor = result.placed_ids.get(wire.to_id)
            step_id = f"wire_{idx}"
            if not from_actor or not to_actor:
                err = f"missing endpoint actor for wire {wire.from_id} <-> {wire.to_id}"
                result.steps.append(BuildStepRecord("wire", step_id, False, error=err))
                result.errors.append(err)
                continue

            resp = self._call_with_retry(
                lambda fa=from_actor, ta=to_actor: self.client.build_wire(fa, ta)
            )
            if resp.get("ok"):
                aid = str((resp.get("data") or {}).get("id", step_id))
                result.steps.append(BuildStepRecord("wire", step_id, True, actor_id=aid))
            else:
                err = str(resp.get("error", "wire failed"))
                result.steps.append(BuildStepRecord("wire", step_id, False, error=err))
                result.errors.append(f"{step_id}: {err}")

        # 6. Verify finished facility via GET /api/factory/layout.
        result.verification = self._verify_facility(blueprint, result.placed_ids)
        result.status = "completed" if not result.errors else "failed"
        self._report(
            f"Finished {blueprint.plan.target_item} factory ({result.status}): "
            f"{len(result.placed_ids)}/{len(blueprint.buildings)} buildables placed, "
            f"{result.verification.get('machines_powered', 0)}/{result.verification.get('machines_checked', 0)} powered."
        )
        return result

    def _place_building(self, b: PlacedBuilding) -> dict[str, Any]:
        # Walk within Build Gun reach before invoking build_place so placement succeeds cleanly
        st = self.client.get_state(peek=True)
        ppos = (st.get("pioneer") or {}).get("position")
        if ppos:
            import math
            d = math.dist((float(ppos.get("x", 0.0)), float(ppos.get("y", 0.0)), float(ppos.get("z", 0.0))), (b.x, b.y, b.z))
            if d > 2200.0:
                self._walk_into_reach({"x": b.x, "y": b.y, "z": b.z}, reach_cm=2200.0)
        return self._call_with_retry(
            lambda: self.client.build_place(
                recipe=b.recipe_class,
                x=b.x,
                y=b.y,
                z=b.z,
                yaw=b.yaw,
                snap_to_grid=(b.role == "foundation"),
                exact_z=(b.role != "miner"),
                resource_node_id=b.resource_node_id,
            )
        )

    def dismantle_temporary(self) -> list[str]:
        """Dismantle any temporary structures placed by this executor via the real Build Gun."""
        dismantled: list[str] = []
        remaining: list[str] = []
        for bid in list(self.temporary_buildings):
            resp = self._call_with_retry(lambda b=bid: self.client.dismantle(building_id=b))
            if resp.get("ok"):
                dismantled.append(bid)
            else:
                remaining.append(bid)
        self.temporary_buildings = remaining
        return dismantled

    def _verify_facility(self, blueprint: FacilityBlueprint, placed_ids: dict[str, str]) -> dict[str, Any]:
        layout_resp = self.client.get_factory_layout(
            x=blueprint.origin_x,
            y=blueprint.origin_y,
            z=blueprint.origin_z,
            radius=50000.0,
        )
        if not layout_resp.get("ok"):
            return {"verified": False, "error": layout_resp.get("error", "layout fetch failed")}

        by_actor = {
            str(b.get("id")): b
            for b in (layout_resp.get("data") or {}).get("buildables", [])
        }
        machine_plan_ids = [b.plan_id for b in blueprint.buildings if b.role == "machine"]
        checked = 0
        powered = 0
        recipes_set = 0
        for pid in machine_plan_ids:
            aid = placed_ids.get(pid)
            if not aid or aid not in by_actor:
                continue
            checked += 1
            info = by_actor[aid]
            if info.get("has_power"):
                powered += 1
            if info.get("recipe") or info.get("recipe_class"):
                recipes_set += 1
        return {
            "verified": checked == len(machine_plan_ids) and powered == checked and recipes_set == checked,
            "machines_expected": len(machine_plan_ids),
            "machines_checked": checked,
            "machines_powered": powered,
            "machines_with_recipe": recipes_set,
        }
