"""Logical 3D facility layout designer on Satisfactory's 8m (800cm) foundation grid.

Takes a ProductionPlan + optional world resource nodes & existing buildables and produces
a complete, collision-free FacilityBlueprint with:
  - 800cm-grid-aligned foundation platform clear of existing buildables
  - Staged machine rows (Extraction -> Smelting -> Primary -> Assembly -> Storage + Power wing)
  - Automatic splitter/merger manifolds (and direct belts for 1-to-1 connections)
  - Walkway power poles wired into a valid single power grid obeying pole connection caps
    (Mk.1=4, Mk.2=7, Mk.3=10) and Satisfactory's 100m (10,000cm) max wire length.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from agent.factory_planner import (
    BASELINE_BUILDABLES,
    BELT_RECIPES,
    ProductionPlan,
    ProductionStage,
)

GRID_SIZE_CM = 800.0
FOUNDATION_HEIGHT_CM = 200.0
MAX_WIRE_LENGTH_CM = 10000.0  # Satisfactory 100m wire limit
SAFE_WIRE_SPAN_CM = 8800.0    # Relay threshold with margin


@dataclass
class PlacedBuilding:
    plan_id: str
    role: str  # foundation, miner, machine, splitter, merger, storage, generator, power_pole
    recipe_class: str
    machine_type: str
    x: float
    y: float
    z: float
    yaw: float
    size_x: float
    size_y: float
    size_z: float
    recipe_to_set: str | None = None
    resource_node_id: str | None = None
    stage_index: int = 0
    item: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "role": self.role,
            "recipe_class": self.recipe_class,
            "machine_type": self.machine_type,
            "x": round(self.x, 1),
            "y": round(self.y, 1),
            "z": round(self.z, 1),
            "yaw": round(self.yaw, 1),
            "size_x": self.size_x,
            "size_y": self.size_y,
            "size_z": self.size_z,
            "recipe_to_set": self.recipe_to_set,
            "resource_node_id": self.resource_node_id,
            "stage_index": self.stage_index,
            "item": self.item,
        }


@dataclass
class ConveyorLink:
    from_id: str
    to_id: str
    item: str
    rate_per_min: float
    belt_recipe: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_id": self.from_id,
            "to_id": self.to_id,
            "item": self.item,
            "rate_per_min": round(self.rate_per_min, 2),
            "belt_recipe": self.belt_recipe,
        }


@dataclass
class WireLink:
    from_id: str
    to_id: str
    distance_cm: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_id": self.from_id,
            "to_id": self.to_id,
            "distance_cm": round(self.distance_cm, 1),
        }


@dataclass
class FacilityBlueprint:
    plan: ProductionPlan
    origin_x: float
    origin_y: float
    origin_z: float
    grid_cols: int
    grid_rows: int
    buildings: list[PlacedBuilding] = field(default_factory=list)
    conveyors: list[ConveyorLink] = field(default_factory=list)
    wires: list[WireLink] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan.to_dict(),
            "origin": {"x": self.origin_x, "y": self.origin_y, "z": self.origin_z},
            "grid": {"cols": self.grid_cols, "rows": self.grid_rows, "tile_cm": GRID_SIZE_CM},
            "counts": {
                "foundations": sum(1 for b in self.buildings if b.role == "foundation"),
                "miners": sum(1 for b in self.buildings if b.role == "miner"),
                "machines": sum(1 for b in self.buildings if b.role == "machine"),
                "splitters": sum(1 for b in self.buildings if b.role == "splitter"),
                "mergers": sum(1 for b in self.buildings if b.role == "merger"),
                "storage": sum(1 for b in self.buildings if b.role == "storage"),
                "generators": sum(1 for b in self.buildings if b.role == "generator"),
                "power_poles": sum(1 for b in self.buildings if b.role == "power_pole"),
                "conveyors": len(self.conveyors),
                "wires": len(self.wires),
            },
            "buildings": [b.to_dict() for b in self.buildings],
            "conveyors": [c.to_dict() for c in self.conveyors],
            "wires": [w.to_dict() for w in self.wires],
            "warnings": list(self.warnings),
        }


def snap_to_grid(val: float) -> float:
    return round(val / GRID_SIZE_CM) * GRID_SIZE_CM


def _dist3(a: PlacedBuilding, b: PlacedBuilding) -> float:
    return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)


def _overlaps_existing(
    origin_x: float,
    origin_y: float,
    width_x: float,
    width_y: float,
    existing_buildables: list[dict[str, Any]],
    margin_cm: float = 400.0,
) -> bool:
    min_x = origin_x - margin_cm
    max_x = origin_x + width_x + margin_cm
    min_y = origin_y - margin_cm
    max_y = origin_y + width_y + margin_cm
    for b in existing_buildables:
        pos = b.get("position") or {}
        bx = float(pos.get("x", 0.0))
        by = float(pos.get("y", 0.0))
        ext = b.get("bounds_extent") or {}
        ex = float(ext.get("x", 400.0))
        ey = float(ext.get("y", 400.0))
        if (bx + ex) > min_x and (bx - ex) < max_x and (by + ey) > min_y and (by - ey) < max_y:
            return True
    return False


def _choose_clear_origin(
    anchor_x: float,
    anchor_y: float,
    anchor_z: float,
    width_x: float,
    width_y: float,
    existing_buildables: list[dict[str, Any]],
) -> tuple[float, float, float]:
    base_x = snap_to_grid(anchor_x)
    base_y = snap_to_grid(anchor_y)
    base_z = round(anchor_z / 100.0) * 100.0 + 100.0  # slight clearance above terrain
    if not existing_buildables:
        return base_x, base_y, base_z

    # Spiral search on the 800cm foundation grid for a clear plot.
    step = max(GRID_SIZE_CM * 2, snap_to_grid(min(width_x, width_y) / 2.0))
    for ring in range(0, 12):
        if ring == 0:
            candidates = [(0, 0)]
        else:
            candidates = []
            for dx in range(-ring, ring + 1):
                candidates.append((dx, -ring))
                candidates.append((dx, ring))
            for dy in range(-ring + 1, ring):
                candidates.append((-ring, dy))
                candidates.append((ring, dy))
        for dx, dy in candidates:
            cx = snap_to_grid(base_x + dx * step)
            cy = snap_to_grid(base_y + dy * step)
            if not _overlaps_existing(cx, cy, width_x, width_y, existing_buildables):
                return cx, cy, base_z
    return base_x, base_y, base_z


def _pick_nodes_for_resource(
    resource: str,
    count: int,
    world_nodes: list[dict[str, Any]],
    used_ids: set[str],
) -> list[dict[str, Any]]:
    res_low = resource.lower()
    matches = [
        n for n in world_nodes
        if not n.get("occupied", False)
        and n.get("id") not in used_ids
        and res_low in str(n.get("resource", "")).lower()
    ]
    matches.sort(key=lambda n: float(n.get("distance", 0.0)))
    chosen = matches[:count]
    for n in chosen:
        if n.get("id"):
            used_ids.add(str(n["id"]))
    return chosen


def _wire_power_network(
    buildings: list[PlacedBuilding],
    pole_tier: int,
    deck_z: float,
    origin_x: float,
    origin_y: float,
    grid_cols: int,
    grid_rows: int,
) -> tuple[list[PlacedBuilding], list[WireLink]]:
    """Place power poles along walkways and wire every powered building into one valid graph."""
    pole_key = f"Power Pole Mk.{max(1, min(3, pole_tier))}"
    pole_spec = BASELINE_BUILDABLES[pole_key]
    max_conns = pole_spec.max_power_connections
    # Reserve up to 2 connections per pole for the pole-to-pole spine (or 1 for endpoints).
    machine_slots_per_pole = max(1, max_conns - 2)

    powered = [
        b for b in buildings
        if b.role in ("miner", "machine", "generator")
    ]
    if not powered:
        return [], []

    # Sort powered buildings spatially along X then Y so nearby machines share a pole.
    powered.sort(key=lambda b: (round(b.x / 1600.0), b.y, b.x))

    new_poles: list[PlacedBuilding] = []
    wires: list[WireLink] = []
    conn_count: dict[str, int] = {}

    def add_wire(a: PlacedBuilding, b: PlacedBuilding) -> None:
        d = _dist3(a, b)
        wires.append(WireLink(from_id=a.plan_id, to_id=b.plan_id, distance_cm=d))
        conn_count[a.plan_id] = conn_count.get(a.plan_id, 0) + 1
        conn_count[b.plan_id] = conn_count.get(b.plan_id, 0) + 1

    # Separate on-platform buildings from remote miners.
    min_x = origin_x
    max_x = origin_x + grid_cols * GRID_SIZE_CM
    min_y = origin_y
    max_y = origin_y + grid_rows * GRID_SIZE_CM

    on_platform: list[PlacedBuilding] = []
    remote: list[PlacedBuilding] = []
    for b in powered:
        if min_x <= b.x <= max_x and min_y <= b.y <= max_y:
            on_platform.append(b)
        else:
            remote.append(b)

    # Create walkway poles along the south corridor (y = origin_y + 200cm) and/or per cluster.
    pole_idx = 0
    cluster_poles: list[PlacedBuilding] = []

    def spawn_pole(px: float, py: float, pz: float) -> PlacedBuilding:
        nonlocal pole_idx
        pole_idx += 1
        p = PlacedBuilding(
            plan_id=f"pole_{pole_idx}",
            role="power_pole",
            recipe_class=pole_spec.recipe_class,
            machine_type=pole_key,
            x=px,
            y=py,
            z=pz,
            yaw=0.0,
            size_x=pole_spec.footprint_cm[0],
            size_y=pole_spec.footprint_cm[1],
            size_z=pole_spec.footprint_cm[2],
            stage_index=4,
        )
        new_poles.append(p)
        conn_count[p.plan_id] = 0
        return p

    # Place poles in a clean collision-free walkway strip along y = origin_y + 150.0
    walkway_y = origin_y + 150.0
    # Group on_platform buildings into chunks of machine_slots_per_pole
    for i in range(0, len(on_platform), machine_slots_per_pole):
        chunk = on_platform[i : i + machine_slots_per_pole]
        avg_x = sum(b.x for b in chunk) / len(chunk)
        # Keep poles separated by at least 300cm along walkway_y
        px = max(origin_x + 200.0, min(max_x - 200.0, avg_x))
        while any(abs(p.x - px) < 300.0 and abs(p.y - walkway_y) < 300.0 for p in new_poles):
            px += 300.0
            if px > max_x - 200.0:
                px = origin_x + 200.0
                walkway_y += 300.0
        pole = spawn_pole(px, walkway_y, deck_z)
        cluster_poles.append(pole)
        for m in chunk:
            # If machine is farther than SAFE_WIRE_SPAN_CM from walkway pole, place intermediate pole
            if _dist3(pole, m) <= SAFE_WIRE_SPAN_CM:
                add_wire(pole, m)
            else:
                mid_p = spawn_pole(m.x, m.y - (m.size_y / 2.0 + 150.0), deck_z)
                add_wire(pole, mid_p)
                add_wire(mid_p, m)

    # Connect walkway spine poles sequentially (using relay poles if > SAFE_WIRE_SPAN_CM apart).
    for idx in range(len(cluster_poles) - 1):
        a = cluster_poles[idx]
        b = cluster_poles[idx + 1]
        dist = _dist3(a, b)
        if dist <= SAFE_WIRE_SPAN_CM:
            add_wire(a, b)
        else:
            steps = math.ceil(dist / SAFE_WIRE_SPAN_CM)
            prev = a
            for s in range(1, steps):
                t = s / steps
                rp = spawn_pole(
                    a.x + (b.x - a.x) * t,
                    a.y + (b.y - a.y) * t,
                    a.z + (b.z - a.z) * t,
                )
                add_wire(prev, rp)
                prev = rp
            add_wire(prev, b)

    # Wire remote miners back to the nearest platform pole with free connections (inserting relays if > 88m).
    for rem in remote:
        if not cluster_poles:
            anchor = spawn_pole(origin_x + 200.0, walkway_y, deck_z)
            cluster_poles.append(anchor)
        # Find a pole with at least 1 free connection
        candidates = [p for p in new_poles if conn_count.get(p.plan_id, 0) < max_conns]
        if not candidates:
            # Branch off by creating a new pole next to the last cluster pole?
            # Instead, if all poles are full, we can't exceed max_conns — shouldn't happen because
            # endpoints have >= 1 free slot (max_conns - 1 for endpoints).
            # Create a fresh pole at the platform edge if needed.
            anchor = spawn_pole(origin_x + 200.0, walkway_y + 300.0, deck_z)
        else:
            candidates.sort(key=lambda p: _dist3(p, rem))
            anchor = candidates[0]

        dist = _dist3(anchor, rem)
        if dist <= SAFE_WIRE_SPAN_CM:
            add_wire(anchor, rem)
        else:
            steps = math.ceil(dist / SAFE_WIRE_SPAN_CM)
            prev = anchor
            for s in range(1, steps):
                t = s / steps
                rp = spawn_pole(
                    anchor.x + (rem.x - anchor.x) * t,
                    anchor.y + (rem.y - anchor.y) * t,
                    anchor.z + (rem.z - anchor.z) * t,
                )
                add_wire(prev, rp)
                prev = rp
            add_wire(prev, rem)

    return new_poles, wires


def design_facility(
    plan: ProductionPlan,
    *,
    anchor: tuple[float, float, float] = (0.0, 0.0, 0.0),
    world_nodes: list[dict[str, Any]] | None = None,
    existing_buildables: list[dict[str, Any]] | None = None,
    pole_tier: int = 1,
) -> FacilityBlueprint:
    """Design a complete 3D Satisfactory facility layout on the 800cm foundation grid."""
    nodes = list(world_nodes or [])
    existing = list(existing_buildables or [])
    warnings: list[str] = []

    belt_recipe = BELT_RECIPES.get(plan.belt_tier, "Recipe_ConveyorBeltMk1")

    # Separate extraction stages from on-platform processing stages.
    extraction_stages = [s for s in plan.stages if s.stage_index == 0]
    process_stages = [s for s in plan.stages if s.stage_index in (1, 2, 3)]
    # Power generators (either from Coal Power plan or auxiliary generators_needed)
    gen_entries: list[tuple[str, int]] = []
    if plan.target_item == "Coal Power":
        for s in plan.stages:
            if s.stage_index == 4:
                gen_entries.append((s.machine_type, s.machine_count))
    else:
        for g_type, g_cnt in plan.generators_needed.items():
            if g_cnt > 0:
                gen_entries.append((g_type, g_cnt))

    # Pick resource nodes if available and anchor platform near the first node.
    used_node_ids: set[str] = set()
    stage_nodes: dict[str, list[dict[str, Any]]] = {}
    first_node_pos: tuple[float, float, float] | None = None
    for st in extraction_stages:
        if st.item == "Water":
            stage_nodes[st.item] = []
            continue
        picked = _pick_nodes_for_resource(st.item, st.machine_count, nodes, used_node_ids)
        stage_nodes[st.item] = picked
        if picked and first_node_pos is None:
            p = picked[0].get("position") or {}
            first_node_pos = (float(p.get("x", 0.0)), float(p.get("y", 0.0)), float(p.get("z", 0.0)))

    if first_node_pos is not None:
        anchor_x = first_node_pos[0] + 1600.0
        anchor_y = first_node_pos[1]
        anchor_z = first_node_pos[2]
    else:
        anchor_x, anchor_y, anchor_z = anchor

    # Compute column X layout:
    # Reserve left walkway (800cm), then each process stage gets a column (2400cm pitch = machine + manifold corridor),
    # then Storage column (1600cm). Power wing sits cleanly in a dedicated row band above/below.
    col_pitch_x = 3200.0  # 4 foundations per stage (clean room for machine + dual splitter/merger corridors)
    row_pitch_y = 1600.0  # 2 foundations per machine row (fits Assembler 1500cm width cleanly with 100cm gap)
    walkway_band_y = 800.0  # 1 foundation south walkway for power poles

    num_process_cols = max(1, len(process_stages))
    max_process_rows = max((s.machine_count for s in process_stages), default=1)
    total_gens = sum(cnt for _, cnt in gen_entries)

    # Power wing placed in its own non-overlapping band along +Y beyond production rows
    power_band_rows = 3 if total_gens > 0 else 0
    prod_width_x = (num_process_cols + 1) * col_pitch_x + 2400.0
    power_width_x = max(1, total_gens) * 1600.0 + 1600.0
    req_width_x = max(prod_width_x, power_width_x)
    req_width_y = walkway_band_y + max_process_rows * row_pitch_y + power_band_rows * 1600.0 + 800.0

    grid_cols = max(4, math.ceil(req_width_x / GRID_SIZE_CM))
    grid_rows = max(4, math.ceil(req_width_y / GRID_SIZE_CM))

    origin_x, origin_y, origin_z = _choose_clear_origin(
        anchor_x, anchor_y, anchor_z,
        grid_cols * GRID_SIZE_CM,
        grid_rows * GRID_SIZE_CM,
        existing,
    )
    deck_z = origin_z + FOUNDATION_HEIGHT_CM

    buildings: list[PlacedBuilding] = []
    conveyors: list[ConveyorLink] = []

    # 1. Lay down 800cm x 800cm Foundation platform.
    f_spec = BASELINE_BUILDABLES["Foundation"]
    f_idx = 0
    for c in range(grid_cols):
        for r in range(grid_rows):
            f_idx += 1
            buildings.append(PlacedBuilding(
                plan_id=f"foundation_{f_idx}",
                role="foundation",
                recipe_class=f_spec.recipe_class,
                machine_type="Foundation",
                x=origin_x + c * GRID_SIZE_CM + GRID_SIZE_CM / 2.0,
                y=origin_y + r * GRID_SIZE_CM + GRID_SIZE_CM / 2.0,
                z=origin_z,
                yaw=0.0,
                size_x=f_spec.footprint_cm[0],
                size_y=f_spec.footprint_cm[1],
                size_z=f_spec.footprint_cm[2],
                stage_index=0,
            ))

    # Track output producer building IDs by item name so downstream stages wire to them.
    item_producers: dict[str, list[PlacedBuilding]] = {}

    # 2. Place Miners (snapped to world nodes when available, else staged west of platform).
    miner_idx = 0
    for st in extraction_stages:
        spec = BASELINE_BUILDABLES[st.machine_type]
        picked = stage_nodes.get(st.item, [])
        placed_for_item: list[PlacedBuilding] = []
        for i in range(st.machine_count):
            miner_idx += 1
            if i < len(picked):
                pos = picked[i].get("position") or {}
                mx = float(pos.get("x", origin_x - 1600.0))
                my = float(pos.get("y", origin_y + 1200.0 + i * 1600.0))
                mz = float(pos.get("z", origin_z))
                node_id = str(picked[i].get("id"))
            else:
                mx = origin_x - 1600.0
                my = origin_y + walkway_band_y + 800.0 + (miner_idx - 1) * 2400.0
                mz = origin_z
                node_id = None
                if st.item != "Water":
                    warnings.append(f"No unoccupied {st.item} node provided for miner_{miner_idx}; placed at planned coordinates.")
            mb = PlacedBuilding(
                plan_id=f"miner_{miner_idx}",
                role="miner",
                recipe_class=spec.recipe_class,
                machine_type=st.machine_type,
                x=mx,
                y=my,
                z=mz,
                yaw=0.0,
                size_x=spec.footprint_cm[0],
                size_y=spec.footprint_cm[1],
                size_z=spec.footprint_cm[2],
                resource_node_id=node_id,
                stage_index=0,
                item=st.item,
            )
            buildings.append(mb)
            placed_for_item.append(mb)
        item_producers[st.item] = placed_for_item

    # 3. Place Production Stage machines in clean columns along +X (yaw=0 -> output faces +X).
    machine_idx = 0
    splitter_idx = 0
    merger_idx = 0
    split_spec = BASELINE_BUILDABLES["Splitter"]
    merge_spec = BASELINE_BUILDABLES["Merger"]

    def connect_stages(
        sources: list[PlacedBuilding],
        targets: list[PlacedBuilding],
        item: str,
        total_rate: float,
        corridor_x: float,
    ) -> None:
        nonlocal splitter_idx, merger_idx
        if not sources or not targets:
            return
        # 1-to-1: direct conveyor belt
        if len(sources) == 1 and len(targets) == 1:
            conveyors.append(ConveyorLink(sources[0].plan_id, targets[0].plan_id, item, total_rate, belt_recipe))
            return

        # Step A: If multiple sources, merge them into a single trunk via a merger chain.
        if len(sources) > 1:
            mergers: list[PlacedBuilding] = []
            for idx, src in enumerate(sources):
                merger_idx += 1
                mx = corridor_x - 350.0
                # Ensure merger never overlaps source machine
                if abs(mx - src.x) < (src.size_x + merge_spec.footprint_cm[0]) / 2.0 + 100.0:
                    mx = src.x + (src.size_x + merge_spec.footprint_cm[0]) / 2.0 + 150.0
                m = PlacedBuilding(
                    plan_id=f"merger_{merger_idx}",
                    role="merger",
                    recipe_class=merge_spec.recipe_class,
                    machine_type="Merger",
                    x=mx,
                    y=src.y,
                    z=deck_z,
                    yaw=0.0,
                    size_x=merge_spec.footprint_cm[0],
                    size_y=merge_spec.footprint_cm[1],
                    size_z=merge_spec.footprint_cm[2],
                    stage_index=src.stage_index,
                    item=item,
                )
                buildings.append(m)
                mergers.append(m)
                conveyors.append(ConveyorLink(src.plan_id, m.plan_id, item, total_rate / len(sources), belt_recipe))
            for idx in range(len(mergers) - 1):
                conveyors.append(ConveyorLink(mergers[idx].plan_id, mergers[idx + 1].plan_id, item, total_rate, belt_recipe))
            trunk_source = mergers[-1]
        else:
            trunk_source = sources[0]

        # Step B: If single target, connect trunk directly; else build a splitter manifold along targets.
        if len(targets) == 1:
            conveyors.append(ConveyorLink(trunk_source.plan_id, targets[0].plan_id, item, total_rate, belt_recipe))
            return

        # Detect whether targets are arranged horizontally along X (like Coal Generators) vs vertically along Y.
        horizontal_targets = len(targets) > 1 and all(abs(t.y - targets[0].y) < 10.0 for t in targets)
        splitters: list[PlacedBuilding] = []
        for idx, tgt in enumerate(targets):
            splitter_idx += 1
            if horizontal_targets:
                sx = tgt.x
                sy = tgt.y - (tgt.size_y + split_spec.footprint_cm[1]) / 2.0 - 150.0
            else:
                sx = corridor_x + 350.0
                if abs(tgt.x - sx) < (tgt.size_x + split_spec.footprint_cm[0]) / 2.0 + 100.0:
                    sx = tgt.x - (tgt.size_x + split_spec.footprint_cm[0]) / 2.0 - 150.0
                sy = tgt.y
            sp = PlacedBuilding(
                plan_id=f"splitter_{splitter_idx}",
                role="splitter",
                recipe_class=split_spec.recipe_class,
                machine_type="Splitter",
                x=sx,
                y=sy,
                z=deck_z,
                yaw=0.0,
                size_x=split_spec.footprint_cm[0],
                size_y=split_spec.footprint_cm[1],
                size_z=split_spec.footprint_cm[2],
                stage_index=tgt.stage_index,
                item=item,
            )
            buildings.append(sp)
            splitters.append(sp)
            conveyors.append(ConveyorLink(sp.plan_id, tgt.plan_id, item, total_rate / len(targets), belt_recipe))
        conveyors.append(ConveyorLink(trunk_source.plan_id, splitters[0].plan_id, item, total_rate, belt_recipe))
        for idx in range(len(splitters) - 1):
            conveyors.append(ConveyorLink(splitters[idx].plan_id, splitters[idx + 1].plan_id, item, total_rate, belt_recipe))

    for col_idx, st in enumerate(process_stages):
        spec = BASELINE_BUILDABLES[st.machine_type]
        col_x = origin_x + 2400.0 + col_idx * col_pitch_x
        placed_stage: list[PlacedBuilding] = []
        for row_idx in range(st.machine_count):
            machine_idx += 1
            my = origin_y + walkway_band_y + 800.0 + row_idx * row_pitch_y
            mb = PlacedBuilding(
                plan_id=f"{st.machine_type.lower()}_{machine_idx}",
                role="machine",
                recipe_class=spec.recipe_class,
                machine_type=st.machine_type,
                x=col_x,
                y=my,
                z=deck_z,
                yaw=0.0,
                size_x=spec.footprint_cm[0],
                size_y=spec.footprint_cm[1],
                size_z=spec.footprint_cm[2],
                recipe_to_set=st.recipe_class,
                stage_index=st.stage_index,
                item=st.item,
            )
            buildings.append(mb)
            placed_stage.append(mb)

        # Wire inputs from upstream item_producers into this stage.
        # Offset corridor_x slightly if a stage has 2 inputs (Assembler / Foundry) so splitters never collide!
        input_items = list(st.input_rates.items())
        for in_idx, (in_item, in_rate) in enumerate(input_items):
            srcs = item_producers.get(in_item, [])
            if srcs:
                # Place corridor cleanly between previous column and this column
                corridor_x = col_x - 1300.0 - in_idx * 600.0
                # Clamp inside platform
                corridor_x = max(origin_x + 500.0, corridor_x)
                connect_stages(srcs, placed_stage, in_item, in_rate, corridor_x)

        item_producers[st.item] = placed_stage

    # 4. Place Output Storage Container at the east end of the production line (for non-power factories).
    if plan.target_item != "Coal Power":
        stor_spec = BASELINE_BUILDABLES["Storage Container"]
        stor_x = origin_x + 2400.0 + num_process_cols * col_pitch_x
        stor_y = origin_y + walkway_band_y + 800.0
        storage = PlacedBuilding(
            plan_id="storage_1",
            role="storage",
            recipe_class=stor_spec.recipe_class,
            machine_type="Storage Container",
            x=stor_x,
            y=stor_y,
            z=deck_z,
            yaw=0.0,
            size_x=stor_spec.footprint_cm[0],
            size_y=stor_spec.footprint_cm[1],
            size_z=stor_spec.footprint_cm[2],
            stage_index=5,
            item=plan.target_item,
        )
        buildings.append(storage)
        final_producers = item_producers.get(plan.target_item, [])
        if final_producers:
            connect_stages(final_producers, [storage], plan.target_item, plan.target_rate_per_min, stor_x - 900.0)

    # 5. Place Power Generators in dedicated power wing along +Y.
    gen_idx = 0
    power_y = origin_y + walkway_band_y + max_process_rows * row_pitch_y + 1800.0
    placed_gens: list[PlacedBuilding] = []
    for g_type, g_cnt in gen_entries:
        g_spec = BASELINE_BUILDABLES[g_type]
        pitch_x = max(1200.0, g_spec.footprint_cm[0] + 400.0)
        for i in range(g_cnt):
            gen_idx += 1
            gx = origin_x + 800.0 + (gen_idx - 1) * pitch_x
            gb = PlacedBuilding(
                plan_id=f"generator_{gen_idx}",
                role="generator",
                recipe_class=g_spec.recipe_class,
                machine_type=g_type,
                x=gx,
                y=power_y,
                z=deck_z,
                yaw=0.0,
                size_x=g_spec.footprint_cm[0],
                size_y=g_spec.footprint_cm[1],
                size_z=g_spec.footprint_cm[2],
                stage_index=4,
            )
            buildings.append(gb)
            placed_gens.append(gb)

    # If Coal Power plan, belt Coal from miners to Coal Generators!
    if plan.target_item == "Coal Power" and placed_gens and item_producers.get("Coal"):
        connect_stages(item_producers["Coal"], placed_gens, "Coal", plan.raw_inputs.get("Coal", 15.0), origin_x + 600.0)

    # 6. Place Power Poles & wire everything into a valid power graph.
    poles, wires = _wire_power_network(
        buildings, pole_tier, deck_z, origin_x, origin_y, grid_cols, grid_rows
    )
    buildings.extend(poles)

    return FacilityBlueprint(
        plan=plan,
        origin_x=origin_x,
        origin_y=origin_y,
        origin_z=origin_z,
        grid_cols=grid_cols,
        grid_rows=grid_rows,
        buildings=buildings,
        conveyors=conveyors,
        wires=wires,
        warnings=warnings,
    )


def validate_blueprint(bp: FacilityBlueprint) -> list[str]:
    """Validate geometry, foundation coverage, conveyor topology, and power graph constraints.

    Returns a list of error strings (empty list means valid).
    """
    errors: list[str] = []
    by_id = {b.plan_id: b for b in bp.buildings}

    # 1. Check 2D AABB overlap between non-foundation buildings (with small 1cm tolerance).
    non_found = [b for b in bp.buildings if b.role != "foundation"]
    for i in range(len(non_found)):
        a = non_found[i]
        for j in range(i + 1, len(non_found)):
            b = non_found[j]
            dx = abs(a.x - b.x)
            dy = abs(a.y - b.y)
            min_dx = (a.size_x + b.size_x) / 2.0 - 1.0
            min_dy = (a.size_y + b.size_y) / 2.0 - 1.0
            if dx < min_dx and dy < min_dy:
                errors.append(f"Overlap between {a.plan_id} and {b.plan_id} (dx={dx:.1f}<{min_dx:.1f}, dy={dy:.1f}<{min_dy:.1f})")

    # 2. Check foundation coverage for all on-platform buildings (machines, splitters, mergers, storage, generators).
    min_fx = bp.origin_x
    max_fx = bp.origin_x + bp.grid_cols * GRID_SIZE_CM
    min_fy = bp.origin_y
    max_fy = bp.origin_y + bp.grid_rows * GRID_SIZE_CM
    for b in non_found:
        if b.role in ("miner", "power_pole"):
            continue
        if not (min_fx <= b.x <= max_fx and min_fy <= b.y <= max_fy):
            errors.append(f"Building {b.plan_id} at ({b.x:.0f}, {b.y:.0f}) lies outside foundation platform")

    # 3. Check conveyor links reference valid buildings and have no self-loops.
    for c in bp.conveyors:
        if c.from_id not in by_id or c.to_id not in by_id:
            errors.append(f"Conveyor references unknown building: {c.from_id} -> {c.to_id}")
        elif c.from_id == c.to_id:
            errors.append(f"Conveyor self-loop on {c.from_id}")

    # 4. Check power pole connection limits & max wire lengths.
    conn_counts: dict[str, int] = {}
    for w in bp.wires:
        if w.from_id not in by_id or w.to_id not in by_id:
            errors.append(f"Wire references unknown building: {w.from_id} -> {w.to_id}")
            continue
        dist = _dist3(by_id[w.from_id], by_id[w.to_id])
        if dist > MAX_WIRE_LENGTH_CM + 1.0:
            errors.append(f"Wire {w.from_id} <-> {w.to_id} exceeds max length ({dist:.0f}cm > {MAX_WIRE_LENGTH_CM:.0f}cm)")
        conn_counts[w.from_id] = conn_counts.get(w.from_id, 0) + 1
        conn_counts[w.to_id] = conn_counts.get(w.to_id, 0) + 1

    for b in bp.buildings:
        if b.role == "power_pole":
            spec = BASELINE_BUILDABLES.get(b.machine_type)
            cap = spec.max_power_connections if spec else 4
            used = conn_counts.get(b.plan_id, 0)
            if used > cap:
                errors.append(f"Power pole {b.plan_id} ({b.machine_type}) exceeds max connections: {used} > {cap}")

    return errors
