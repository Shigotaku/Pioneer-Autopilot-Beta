"""Production chain & ratio solver for Pioneer Autopilot v2.

Computes exact machine counts, input/output item rates (items/min), raw ore demand,
belt tier & parallel-line splitting, power draw (MW) + generator counts, and total
building material costs using either live recipes from GET /api/recipes or the
built-in Satisfactory 1.2 baseline catalog.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

BELT_CAPACITIES: dict[int, float] = {
    1: 60.0,
    2: 120.0,
    3: 270.0,
    4: 480.0,
    5: 780.0,
    6: 1200.0,
}

BELT_RECIPES: dict[int, str] = {
    1: "Recipe_ConveyorBeltMk1",
    2: "Recipe_ConveyorBeltMk2",
    3: "Recipe_ConveyorBeltMk3",
    4: "Recipe_ConveyorBeltMk4",
    5: "Recipe_ConveyorBeltMk5",
    6: "Recipe_ConveyorBeltMk6",
}

PURITY_MULTIPLIER: dict[str, float] = {
    "impure": 0.5,
    "normal": 1.0,
    "pure": 2.0,
}

MINER_BASE_RATE: dict[int, float] = {
    1: 60.0,   # Miner Mk.1 on normal node = 60/min
    2: 120.0,  # Miner Mk.2 on normal node = 120/min
    3: 240.0,  # Miner Mk.3 on normal node = 240/min
}

RAW_RESOURCES: set[str] = {
    "Iron Ore",
    "Copper Ore",
    "Limestone",
    "Coal",
    "Caterium Ore",
    "Raw Quartz",
    "Sulfur",
    "Bauxite",
    "Uranium",
    "Water",
    "Crude Oil",
}


@dataclass(frozen=True)
class RecipeDef:
    recipe_class: str
    name: str
    machine: str  # Smelter, Constructor, Assembler, Foundry, Refinery
    duration: float  # seconds per craft cycle
    inputs: dict[str, float]
    outputs: dict[str, float]
    power_mw: float

    @property
    def outputs_per_min(self) -> dict[str, float]:
        factor = 60.0 / self.duration
        return {k: v * factor for k, v in self.outputs.items()}

    @property
    def inputs_per_min(self) -> dict[str, float]:
        factor = 60.0 / self.duration
        return {k: v * factor for k, v in self.inputs.items()}


@dataclass(frozen=True)
class BuildableSpec:
    recipe_class: str
    name: str
    footprint_cm: tuple[float, float, float]  # (length_x, width_y, height_z)
    power_mw: float  # positive = consumption, negative = production
    build_cost: dict[str, int]
    max_power_connections: int = 1


# Satisfactory 1.2 accurate baseline building specs (dimensions in cm = Unreal units)
BASELINE_BUILDABLES: dict[str, BuildableSpec] = {
    "Foundation": BuildableSpec("Recipe_Foundation_8x2_01", "Foundation 8m x 2m", (800.0, 800.0, 200.0), 0.0, {"Concrete": 5}, 0),
    "Miner Mk.1": BuildableSpec("Recipe_MinerMk1", "Miner Mk.1", (600.0, 1400.0, 1800.0), 5.0, {"Portable Miner": 1, "Iron Plate": 10, "Concrete": 10}, 1),
    "Miner Mk.2": BuildableSpec("Recipe_MinerMk2", "Miner Mk.2", (600.0, 1400.0, 1800.0), 15.0, {"Portable Miner": 2, "Encased Industrial Beam": 10, "Steel Pipe": 20, "Modular Frame": 10}, 1),
    "Miner Mk.3": BuildableSpec("Recipe_MinerMk3", "Miner Mk.3", (600.0, 1400.0, 1800.0), 45.0, {"Portable Miner": 3, "Steel Pipe": 50, "Supercomputer": 5, "Fused Modular Frame": 10, "Turbo Motor": 3}, 1),
    "Smelter": BuildableSpec("Recipe_SmelterMk1", "Smelter", (600.0, 900.0, 900.0), 4.0, {"Iron Rod": 5, "Wire": 8}, 1),
    "Foundry": BuildableSpec("Recipe_FoundryMk1", "Foundry", (1000.0, 900.0, 900.0), 16.0, {"Modular Frame": 10, "Rotor": 10, "Concrete": 20}, 1),
    "Constructor": BuildableSpec("Recipe_ConstructorMk1", "Constructor", (800.0, 1000.0, 800.0), 4.0, {"Reinforced Iron Plate": 2, "Cable": 8}, 1),
    "Assembler": BuildableSpec("Recipe_AssemblerMk1", "Assembler", (1000.0, 1500.0, 1100.0), 15.0, {"Reinforced Iron Plate": 8, "Rotor": 4, "Cable": 10}, 1),
    "Storage Container": BuildableSpec("Recipe_StorageContainerMk1", "Storage Container", (500.0, 1000.0, 400.0), 0.0, {"Iron Plate": 10, "Iron Rod": 10}, 0),
    "Splitter": BuildableSpec("Recipe_ConveyorAttachmentSplitter", "Conveyor Splitter", (400.0, 400.0, 400.0), 0.0, {"Iron Plate": 2, "Cable": 2}, 0),
    "Merger": BuildableSpec("Recipe_ConveyorAttachmentMerger", "Conveyor Merger", (400.0, 400.0, 400.0), 0.0, {"Iron Plate": 2, "Iron Rod": 2}, 0),
    "Power Pole Mk.1": BuildableSpec("Recipe_PowerPoleMk1", "Power Pole Mk.1", (100.0, 100.0, 700.0), 0.0, {"Wire": 3, "Iron Rod": 1, "Concrete": 1}, 4),
    "Power Pole Mk.2": BuildableSpec("Recipe_PowerPoleMk2", "Power Pole Mk.2", (100.0, 100.0, 700.0), 0.0, {"Quickwire": 6, "Iron Rod": 2, "Concrete": 2}, 7),
    "Power Pole Mk.3": BuildableSpec("Recipe_PowerPoleMk3", "Power Pole Mk.3", (100.0, 100.0, 700.0), 0.0, {"High-Speed Connector": 2, "Steel Pipe": 2, "Rubber": 3}, 10),
    "Biomass Burner": BuildableSpec("Recipe_GeneratorBiomass", "Biomass Burner", (800.0, 800.0, 700.0), -30.0, {"Iron Plate": 15, "Iron Rod": 15, "Wire": 25}, 1),
    "Coal Generator": BuildableSpec("Recipe_GeneratorCoal", "Coal-Powered Generator", (1000.0, 2600.0, 3600.0), -75.0, {"Reinforced Iron Plate": 20, "Rotor": 10, "Cable": 30}, 1),
    "Water Extractor": BuildableSpec("Recipe_WaterPump", "Water Extractor", (2000.0, 2000.0, 1800.0), 20.0, {"Copper Sheet": 20, "Reinforced Iron Plate": 10, "Rotor": 10}, 1),
}

# Satisfactory 1.2 baseline production recipes (exact vanilla rates)
BASELINE_RECIPES: dict[str, RecipeDef] = {
    "Iron Ingot": RecipeDef("Recipe_IngotIron", "Iron Ingot", "Smelter", 2.0, {"Iron Ore": 1}, {"Iron Ingot": 1}, 4.0),
    "Copper Ingot": RecipeDef("Recipe_IngotCopper", "Copper Ingot", "Smelter", 2.0, {"Copper Ore": 1}, {"Copper Ingot": 1}, 4.0),
    "Steel Ingot": RecipeDef("Recipe_IngotSteel", "Steel Ingot", "Foundry", 4.0, {"Iron Ore": 3, "Coal": 3}, {"Steel Ingot": 3}, 16.0),
    "Iron Plate": RecipeDef("Recipe_IronPlate", "Iron Plate", "Constructor", 6.0, {"Iron Ingot": 3}, {"Iron Plate": 2}, 4.0),
    "Iron Rod": RecipeDef("Recipe_IronRod", "Iron Rod", "Constructor", 4.0, {"Iron Ingot": 1}, {"Iron Rod": 1}, 4.0),
    "Screw": RecipeDef("Recipe_Screw", "Screw", "Constructor", 6.0, {"Iron Rod": 1}, {"Screw": 4}, 4.0),
    "Wire": RecipeDef("Recipe_Wire", "Wire", "Constructor", 4.0, {"Copper Ingot": 1}, {"Wire": 2}, 4.0),
    "Cable": RecipeDef("Recipe_Cable", "Cable", "Constructor", 2.0, {"Wire": 2}, {"Cable": 1}, 4.0),
    "Concrete": RecipeDef("Recipe_Concrete", "Concrete", "Constructor", 4.0, {"Limestone": 3}, {"Concrete": 1}, 4.0),
    "Copper Sheet": RecipeDef("Recipe_CopperSheet", "Copper Sheet", "Constructor", 6.0, {"Copper Ingot": 2}, {"Copper Sheet": 1}, 4.0),
    "Steel Beam": RecipeDef("Recipe_SteelBeam", "Steel Beam", "Constructor", 4.0, {"Steel Ingot": 4}, {"Steel Beam": 1}, 4.0),
    "Steel Pipe": RecipeDef("Recipe_SteelPipe", "Steel Pipe", "Constructor", 6.0, {"Steel Ingot": 3}, {"Steel Pipe": 2}, 4.0),
    "Reinforced Iron Plate": RecipeDef("Recipe_IronPlateReinforced", "Reinforced Iron Plate", "Assembler", 12.0, {"Iron Plate": 6, "Screw": 12}, {"Reinforced Iron Plate": 1}, 15.0),
    "Rotor": RecipeDef("Recipe_Rotor", "Rotor", "Assembler", 15.0, {"Iron Rod": 5, "Screw": 25}, {"Rotor": 1}, 15.0),
    "Modular Frame": RecipeDef("Recipe_ModularFrame", "Modular Frame", "Assembler", 60.0, {"Reinforced Iron Plate": 3, "Iron Rod": 12}, {"Modular Frame": 2}, 15.0),
    "Smart Plating": RecipeDef("Recipe_SpaceElevatorPart_1", "Smart Plating", "Assembler", 30.0, {"Reinforced Iron Plate": 1, "Rotor": 1}, {"Smart Plating": 1}, 15.0),
    "Stator": RecipeDef("Recipe_Stator", "Stator", "Assembler", 12.0, {"Steel Pipe": 3, "Wire": 8}, {"Stator": 1}, 15.0),
    "Motor": RecipeDef("Recipe_Motor", "Motor", "Assembler", 12.0, {"Rotor": 2, "Stator": 2}, {"Motor": 1}, 15.0),
    "Encased Industrial Beam": RecipeDef("Recipe_EncasedIndustrialBeam", "Encased Industrial Beam", "Assembler", 10.0, {"Steel Beam": 3, "Concrete": 6}, {"Encased Industrial Beam": 1}, 15.0),
}

ITEM_ALIASES: dict[str, str] = {
    "iron plate": "Iron Plate",
    "iron plates": "Iron Plate",
    "plates": "Iron Plate",
    "iron rod": "Iron Rod",
    "iron rods": "Iron Rod",
    "rods": "Iron Rod",
    "screw": "Screw",
    "screws": "Screw",
    "iron ingot": "Iron Ingot",
    "iron ingots": "Iron Ingot",
    "copper ingot": "Copper Ingot",
    "copper ingots": "Copper Ingot",
    "steel ingot": "Steel Ingot",
    "steel ingots": "Steel Ingot",
    "steel beam": "Steel Beam",
    "steel beams": "Steel Beam",
    "steel pipe": "Steel Pipe",
    "steel pipes": "Steel Pipe",
    "wire": "Wire",
    "wires": "Wire",
    "cable": "Cable",
    "cables": "Cable",
    "concrete": "Concrete",
    "copper sheet": "Copper Sheet",
    "copper sheets": "Copper Sheet",
    "reinforced iron plate": "Reinforced Iron Plate",
    "reinforced iron plates": "Reinforced Iron Plate",
    "rip": "Reinforced Iron Plate",
    "rotor": "Rotor",
    "rotors": "Rotor",
    "modular frame": "Modular Frame",
    "modular frames": "Modular Frame",
    "smart plating": "Smart Plating",
    "stator": "Stator",
    "stators": "Stator",
    "motor": "Motor",
    "motors": "Motor",
    "encased industrial beam": "Encased Industrial Beam",
    "encased industrial beams": "Encased Industrial Beam",
    "coal power": "Coal Power",
    "coal generator": "Coal Power",
    "coal generators": "Coal Power",
    "power": "Coal Power",
}

STAGE_ORDER: dict[str, int] = {
    "Miner Mk.1": 0,
    "Miner Mk.2": 0,
    "Miner Mk.3": 0,
    "Water Extractor": 0,
    "Smelter": 1,
    "Foundry": 1,
    "Constructor": 2,
    "Assembler": 3,
    "Coal Generator": 4,
    "Biomass Burner": 4,
    "Storage Container": 5,
}

STAGE_LABELS: dict[int, str] = {
    0: "Extraction",
    1: "Smelting",
    2: "Primary",
    3: "Assembly",
    4: "Power",
    5: "Storage",
}


def normalize_item_name(name: str) -> str:
    key = " ".join(name.strip().lower().split())
    if key in ITEM_ALIASES:
        return ITEM_ALIASES[key]
    for canonical in BASELINE_RECIPES:
        if canonical.lower() == key:
            return canonical
    for raw in RAW_RESOURCES:
        if raw.lower() == key:
            return raw
    return name.strip()


def _machine_from_produced_in(produced_in: list[str]) -> str | None:
    joined = " ".join(produced_in).lower()
    if "foundry" in joined:
        return "Foundry"
    if "smelter" in joined:
        return "Smelter"
    if "constructor" in joined:
        return "Constructor"
    if "assembler" in joined:
        return "Assembler"
    return None


class RecipeCatalog:
    """Recipe & buildable catalog backed by Satisfactory 1.2 baseline + live /api/recipes."""

    def __init__(
        self,
        recipes: dict[str, RecipeDef] | None = None,
        buildables: dict[str, BuildableSpec] | None = None,
    ) -> None:
        self.recipes: dict[str, RecipeDef] = dict(recipes or BASELINE_RECIPES)
        self.buildables: dict[str, BuildableSpec] = dict(buildables or BASELINE_BUILDABLES)

    @classmethod
    def from_api(cls, api_data: dict[str, Any]) -> "RecipeCatalog":
        catalog = cls()
        for r in api_data.get("production_recipes", []):
            machine = _machine_from_produced_in(r.get("produced_in", []))
            if not machine:
                continue
            outputs = {o["item"]: float(o["amount"]) for o in r.get("outputs", []) if o.get("item")}
            inputs = {i["item"]: float(i["amount"]) for i in r.get("inputs", []) if i.get("item")}
            duration = float(r.get("duration", 0.0))
            if not outputs or duration <= 0:
                continue
            primary_out = next(iter(outputs))
            # Prefer default (non-alternate) recipes when merging live data.
            cls_name = str(r.get("class", ""))
            if "Alternate" in cls_name and primary_out in catalog.recipes:
                continue
            power_mw = catalog.buildables.get(machine, BASELINE_BUILDABLES["Constructor"]).power_mw
            catalog.recipes[primary_out] = RecipeDef(
                recipe_class=cls_name,
                name=str(r.get("name", primary_out)),
                machine=machine,
                duration=duration,
                inputs=inputs,
                outputs=outputs,
                power_mw=power_mw,
            )
        return catalog

    def get_recipe(self, item: str) -> RecipeDef | None:
        canonical = normalize_item_name(item)
        return self.recipes.get(canonical)


@dataclass
class ProductionStage:
    stage_index: int
    stage_name: str
    item: str
    recipe_class: str
    machine_type: str
    machine_count: int
    target_rate_per_min: float
    effective_clock: float
    input_rates: dict[str, float]
    output_rates: dict[str, float]
    power_mw: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_index": self.stage_index,
            "stage_name": self.stage_name,
            "item": self.item,
            "recipe_class": self.recipe_class,
            "machine_type": self.machine_type,
            "machine_count": self.machine_count,
            "target_rate_per_min": round(self.target_rate_per_min, 2),
            "effective_clock": round(self.effective_clock, 3),
            "input_rates": {k: round(v, 2) for k, v in self.input_rates.items()},
            "output_rates": {k: round(v, 2) for k, v in self.output_rates.items()},
            "power_mw": round(self.power_mw, 2),
        }


@dataclass
class ProductionPlan:
    target_item: str
    target_rate_per_min: float
    stages: list[ProductionStage]
    raw_inputs: dict[str, float]
    belt_tier: int
    belt_capacity: float
    belt_lines_needed: dict[str, int]
    total_power_mw: float
    power_generated_mw: float
    generators_needed: dict[str, int]
    build_materials: dict[str, int]
    miner_tier: int = 1
    node_purity: str = "normal"
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_item": self.target_item,
            "target_rate_per_min": round(self.target_rate_per_min, 2),
            "stages": [s.to_dict() for s in self.stages],
            "raw_inputs": {k: round(v, 2) for k, v in self.raw_inputs.items()},
            "belt_tier": self.belt_tier,
            "belt_capacity": self.belt_capacity,
            "belt_lines_needed": dict(self.belt_lines_needed),
            "total_power_mw": round(self.total_power_mw, 2),
            "power_generated_mw": round(self.power_generated_mw, 2),
            "generators_needed": dict(self.generators_needed),
            "build_materials": dict(self.build_materials),
            "miner_tier": self.miner_tier,
            "node_purity": self.node_purity,
            "notes": list(self.notes),
        }


def _select_belt_tier(max_flow: float, max_belt_tier: int) -> tuple[int, float]:
    clamped = max(1, min(6, max_belt_tier))
    for tier in range(1, clamped + 1):
        if BELT_CAPACITIES[tier] >= max_flow:
            return tier, BELT_CAPACITIES[tier]
    return clamped, BELT_CAPACITIES[clamped]


def _accumulate_cost(total: dict[str, int], cost: dict[str, int], count: int) -> None:
    if count <= 0:
        return
    for item, amt in cost.items():
        total[item] = total.get(item, 0) + amt * count


def plan_coal_power(
    target_mw: float = 150.0,
    max_belt_tier: int = 2,
    miner_tier: int = 1,
    node_purity: str = "normal",
    catalog: RecipeCatalog | None = None,
) -> ProductionPlan:
    """Plan a self-contained Coal Power Plant for target_mw (each Coal Generator = 75 MW)."""
    cat = catalog or RecipeCatalog()
    if target_mw <= 0:
        raise ValueError("target_mw must be positive")
    gen_count = max(1, math.ceil(target_mw / 75.0))
    coal_rate = gen_count * 15.0
    water_rate = gen_count * 45.0

    miner_key = f"Miner Mk.{max(1, min(3, miner_tier))}"
    miner_rate = MINER_BASE_RATE[max(1, min(3, miner_tier))] * PURITY_MULTIPLIER.get(node_purity.lower(), 1.0)
    miner_count = max(1, math.ceil(coal_rate / miner_rate))
    water_extractors = max(1, math.ceil(water_rate / 120.0))

    belt_tier, belt_cap = _select_belt_tier(coal_rate, max_belt_tier)
    belt_lines = {"Coal": max(1, math.ceil(coal_rate / belt_cap))}

    stages = [
        ProductionStage(
            stage_index=0,
            stage_name="Extraction",
            item="Coal",
            recipe_class=cat.buildables[miner_key].recipe_class,
            machine_type=miner_key,
            machine_count=miner_count,
            target_rate_per_min=coal_rate,
            effective_clock=min(1.0, coal_rate / (miner_count * miner_rate)),
            input_rates={},
            output_rates={"Coal": coal_rate},
            power_mw=miner_count * cat.buildables[miner_key].power_mw,
        ),
        ProductionStage(
            stage_index=0,
            stage_name="Extraction",
            item="Water",
            recipe_class=cat.buildables["Water Extractor"].recipe_class,
            machine_type="Water Extractor",
            machine_count=water_extractors,
            target_rate_per_min=water_rate,
            effective_clock=min(1.0, water_rate / (water_extractors * 120.0)),
            input_rates={},
            output_rates={"Water": water_rate},
            power_mw=water_extractors * cat.buildables["Water Extractor"].power_mw,
        ),
        ProductionStage(
            stage_index=4,
            stage_name="Power",
            item="Coal Power",
            recipe_class=cat.buildables["Coal Generator"].recipe_class,
            machine_type="Coal Generator",
            machine_count=gen_count,
            target_rate_per_min=gen_count * 75.0,
            effective_clock=1.0,
            input_rates={"Coal": coal_rate, "Water": water_rate},
            output_rates={"Power (MW)": gen_count * 75.0},
            power_mw=0.0,
        ),
    ]

    aux_power = sum(s.power_mw for s in stages)
    gen_mw = gen_count * 75.0
    materials: dict[str, int] = {}
    _accumulate_cost(materials, cat.buildables[miner_key].build_cost, miner_count)
    _accumulate_cost(materials, cat.buildables["Water Extractor"].build_cost, water_extractors)
    _accumulate_cost(materials, cat.buildables["Coal Generator"].build_cost, gen_count)
    _accumulate_cost(materials, cat.buildables["Foundation"].build_cost, max(6, gen_count * 4))
    _accumulate_cost(materials, cat.buildables["Power Pole Mk.1"].build_cost, max(2, gen_count))

    notes = [
        f"Generates {gen_mw:.0f} MW gross ({gen_mw - aux_power:.0f} MW net after {aux_power:.0f} MW extraction).",
        f"Requires {water_extractors} Water Extractor(s) ({water_rate:.0f} m3/min) near a water body.",
    ]
    return ProductionPlan(
        target_item="Coal Power",
        target_rate_per_min=gen_mw,
        stages=stages,
        raw_inputs={"Coal": coal_rate, "Water": water_rate},
        belt_tier=belt_tier,
        belt_capacity=belt_cap,
        belt_lines_needed=belt_lines,
        total_power_mw=aux_power,
        power_generated_mw=gen_mw,
        generators_needed={"Coal Generator": gen_count},
        build_materials=materials,
        miner_tier=miner_tier,
        node_purity=node_purity,
        notes=notes,
    )


def plan_factory(
    target_item: str,
    target_rate: float | None = None,
    *,
    max_belt_tier: int = 2,
    miner_tier: int = 1,
    node_purity: str = "normal",
    power_source: str = "auto",
    catalog: RecipeCatalog | None = None,
) -> ProductionPlan:
    """Solve a complete Satisfactory production chain for target_item at target_rate items/min."""
    cat = catalog or RecipeCatalog()
    canonical = normalize_item_name(target_item)
    if canonical == "Coal Power":
        return plan_coal_power(
            target_mw=float(target_rate or 150.0),
            max_belt_tier=max_belt_tier,
            miner_tier=miner_tier,
            node_purity=node_purity,
            catalog=cat,
        )

    top_recipe = cat.get_recipe(canonical)
    if not top_recipe:
        raise ValueError(f"Unknown target item or no recipe available: {target_item!r}")

    if target_rate is None:
        # Default to 1 full machine's output rate (clean starter module).
        target_rate = top_recipe.outputs_per_min[canonical]
    if target_rate <= 0:
        raise ValueError("target_rate must be positive")

    # 1. Recursively accumulate item demands across the DAG (aggregating shared intermediates).
    demand: dict[str, float] = {}
    raw_inputs: dict[str, float] = {}
    depth: dict[str, int] = {}

    def walk(item: str, rate: float, cur_depth: int) -> None:
        if item in RAW_RESOURCES or cat.get_recipe(item) is None:
            raw_inputs[item] = raw_inputs.get(item, 0.0) + rate
            return
        demand[item] = demand.get(item, 0.0) + rate
        depth[item] = max(depth.get(item, 0), cur_depth)
        rec = cat.get_recipe(item)
        assert rec is not None
        out_rate = rec.outputs_per_min[item]
        scale = rate / out_rate
        for ing, ing_per_min in rec.inputs_per_min.items():
            walk(ing, ing_per_min * scale, cur_depth + 1)

    walk(canonical, float(target_rate), 0)

    # 2. Build Extraction stages for raw ores.
    miner_tier_clamped = max(1, min(3, miner_tier))
    miner_key = f"Miner Mk.{miner_tier_clamped}"
    miner_spec = cat.buildables[miner_key]
    miner_unit_rate = MINER_BASE_RATE[miner_tier_clamped] * PURITY_MULTIPLIER.get(node_purity.lower(), 1.0)

    stages: list[ProductionStage] = []
    for raw_item, rate in sorted(raw_inputs.items()):
        if raw_item == "Water":
            count = max(1, math.ceil(rate / 120.0))
            spec = cat.buildables["Water Extractor"]
            stages.append(ProductionStage(
                stage_index=0,
                stage_name="Extraction",
                item=raw_item,
                recipe_class=spec.recipe_class,
                machine_type="Water Extractor",
                machine_count=count,
                target_rate_per_min=rate,
                effective_clock=min(1.0, rate / (count * 120.0)),
                input_rates={},
                output_rates={raw_item: rate},
                power_mw=count * spec.power_mw,
            ))
        else:
            count = max(1, math.ceil(rate / miner_unit_rate))
            stages.append(ProductionStage(
                stage_index=0,
                stage_name="Extraction",
                item=raw_item,
                recipe_class=miner_spec.recipe_class,
                machine_type=miner_key,
                machine_count=count,
                target_rate_per_min=rate,
                effective_clock=min(1.0, rate / (count * miner_unit_rate)),
                input_rates={},
                output_rates={raw_item: rate},
                power_mw=count * miner_spec.power_mw,
            ))

    # 3. Build production stages ordered upstream -> downstream (highest depth first).
    ordered_items = sorted(demand.keys(), key=lambda it: (-depth[it], STAGE_ORDER.get(cat.recipes[it].machine, 2), it))
    for item in ordered_items:
        rec = cat.recipes[item]
        rate = demand[item]
        out_per_machine = rec.outputs_per_min[item]
        count = max(1, math.ceil((rate / out_per_machine) - 1e-9))
        eff_clock = min(1.0, rate / (count * out_per_machine))
        scale = rate / out_per_machine
        in_rates = {k: v * scale for k, v in rec.inputs_per_min.items()}
        st_idx = STAGE_ORDER.get(rec.machine, 2)
        stages.append(ProductionStage(
            stage_index=st_idx,
            stage_name=STAGE_LABELS.get(st_idx, "Processing"),
            item=item,
            recipe_class=rec.recipe_class,
            machine_type=rec.machine,
            machine_count=count,
            target_rate_per_min=rate,
            effective_clock=eff_clock,
            input_rates=in_rates,
            output_rates={item: rate},
            power_mw=count * rec.power_mw,
        ))

    # 4. Belt tier & parallel belt-line splitting.
    all_flows: dict[str, float] = {}
    for s in stages:
        for it, rt in s.output_rates.items():
            all_flows[it] = max(all_flows.get(it, 0.0), rt)
    max_flow = max(all_flows.values(), default=60.0)
    belt_tier, belt_cap = _select_belt_tier(max_flow, max_belt_tier)
    belt_lines: dict[str, int] = {
        it: max(1, math.ceil((rt / belt_cap) - 1e-9))
        for it, rt in sorted(all_flows.items())
    }
    notes: list[str] = []
    for it, lines in belt_lines.items():
        if lines > 1:
            notes.append(f"{it} ({all_flows[it]:.0f}/min) exceeds Mk.{belt_tier} belt ({belt_cap:.0f}/min) -> split across {lines} parallel belt lines.")

    # 5. Power demand & generator sizing.
    total_power_mw = sum(s.power_mw for s in stages)
    if power_source == "coal" or (power_source == "auto" and total_power_mw > 90.0):
        gen_type = "Coal Generator"
        gen_mw_each = 75.0
    else:
        gen_type = "Biomass Burner"
        gen_mw_each = 30.0
    gen_count = max(1, math.ceil((total_power_mw / gen_mw_each) - 1e-9)) if total_power_mw > 0 else 0
    generators_needed = {gen_type: gen_count} if gen_count > 0 else {}
    power_generated_mw = gen_count * gen_mw_each

    # 6. Total building material costs (machines + generators + storage + estimated foundations/logistics).
    materials: dict[str, int] = {}
    total_machines = 0
    for s in stages:
        spec = cat.buildables.get(s.machine_type)
        if spec:
            _accumulate_cost(materials, spec.build_cost, s.machine_count)
        total_machines += s.machine_count
    for g_name, g_cnt in generators_needed.items():
        _accumulate_cost(materials, cat.buildables[g_name].build_cost, g_cnt)
    _accumulate_cost(materials, cat.buildables["Storage Container"].build_cost, 1)

    est_foundations = max(9, total_machines * 4)
    est_splitters = max(0, total_machines - len(stages))
    est_poles = max(2, math.ceil((total_machines + gen_count) / 3))
    _accumulate_cost(materials, cat.buildables["Foundation"].build_cost, est_foundations)
    _accumulate_cost(materials, cat.buildables["Splitter"].build_cost, est_splitters)
    _accumulate_cost(materials, cat.buildables["Merger"].build_cost, est_splitters)
    _accumulate_cost(materials, cat.buildables["Power Pole Mk.1"].build_cost, est_poles)

    return ProductionPlan(
        target_item=canonical,
        target_rate_per_min=float(target_rate),
        stages=stages,
        raw_inputs=raw_inputs,
        belt_tier=belt_tier,
        belt_capacity=belt_cap,
        belt_lines_needed=belt_lines,
        total_power_mw=total_power_mw,
        power_generated_mw=power_generated_mw,
        generators_needed=generators_needed,
        build_materials=materials,
        miner_tier=miner_tier_clamped,
        node_purity=node_purity,
        notes=notes,
    )
