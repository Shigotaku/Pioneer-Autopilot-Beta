"""Dual-mode physical agent loop for Pioneer Autopilot.

Plays Satisfactory like a real human player from Sora's camera:
- Grounded walking only (no teleporting).
- Real in-world mining at resource nodes (<= 350cm).
- Real in-world crafting at a placed Craft Bench (<= 400cm).
  When no Craft Bench is nearby and the pioneer has materials (3 Iron Plate, 3 Iron Rod),
  places a temporary Craft Bench with the real Build Gun, crafts, and then dismantles
  that temporary bench with the Build Gun when done so 100% of materials return to inventory.
- Real in-world HUB interaction (<= 500cm), placing the HUB if HUB Parts are in inventory
  or announcing the required onboarding step cleanly.
- Locked-recipe fallback, flexible recipe-name matching (_C optional), and chat deduplication.
"""

from __future__ import annotations

import argparse
import atexit
import math
import signal
import re
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from agent.client import ModApiError, PioneerClient, _pioneer_is_dead
from typing import Callable

from agent.chat_port import ChatPort
from agent.defender import (REMAINS_REACH_CM, DefenderAgent, _xyz_of, combat_was_kill,
                            nearest_close_remains, remains_blocked_by)
from agent.forage_heal import DepletedSpots, is_foliage_pickup, select_forward_cylinder_berry
from agent.health import HealthAgent, TopDirective
from agent.llm import LLMClient, build_llm
from agent.scout import ScoutAgent
from agent.base_site import format_site, placement_offsets, rank_base_sites
from agent.shared_memory import SharedMemory
from agent.objectives import (
    ONBOARDING_ACTIONS,
    DecisionLog,
    ObjectiveSnapshot,
    order_objective_costs,
    raw_source,
    aligned_gather_target,
    canonical_item,
)
from agent.mining_config import (
    IRON_ORE_PER_NODE,
    LIMESTONE_PER_NODE,
    MAX_ORE_PER_NODE,
    MIN_ORE_PER_NODE,
    ORE_STACK_SIZE,
    STACK_MINED_RESOURCES,
    max_ore_for,
    cap_target_to_capacity,
    free_inventory_slots,
    inventory_can_accept_ore,
    parse_collection_target,
    remaining_ore_capacity,
    select_ore_target,
)
from agent.ore_access import MINING_GOAL_STACK, OreAccessScanner
from agent.mining_recovery import DepletedTracker, GameTimeStall, is_surface_deposit
from agent.self_improve import SelfImprover, enabled as self_improve_enabled
from agent.wall_detour import WallDetourRouter, dist2d as wall_dist2d
from agent.scanner_ping import ScannerPing

# Hand-craft recipes the planner knows how to chain (product -> (recipe class, ingredients, per_craft)).
CRAFT_CHAINS: dict[str, tuple[str, dict[str, int], int]] = {
    "Iron Ingot": ("Recipe_IngotIron_C", {"Iron Ore": 1}, 1),
    "Copper Ingot": ("Recipe_IngotCopper_C", {"Copper Ore": 1}, 1),
    "Iron Plate": ("Recipe_IronPlate_C", {"Iron Ingot": 3}, 2),
    "Iron Rod": ("Recipe_IronRod_C", {"Iron Ingot": 1}, 1),
    "Screw": ("Recipe_Screw_C", {"Iron Rod": 1}, 4),
    "Wire": ("Recipe_Wire_C", {"Copper Ingot": 1}, 2),
    "Cable": ("Recipe_Cable_C", {"Wire": 2}, 1),
    "Concrete": ("Recipe_Concrete_C", {"Limestone": 3}, 1),
}

WORKBENCH_COST: dict[str, int] = {"Iron Plate": 3, "Iron Rod": 3}
WORKBENCH_EASY_WALK_CM = 2500.0
WORKBENCH_REACH_CM = 400.0
MINE_REACH_CM = 340.0
HUB_REACH_CM = 480.0
BUILD_GUN_REACH_CM = 2400.0

RAW_RESOURCES = {"Iron Ore", "Copper Ore", "Limestone", "Coal", "Caterium Ore", "Raw Quartz", "Sulfur"}

# Early-game OBJECTIVE minimums used by the no-HUB fallback (item, minimum wanted in inventory).
# These decide WHETHER a resource still needs gathering. HOW MUCH to mine comes from the shared
# stack rule in agent/mining_config.py (100..200 per node, or Sora's live overlay target).
NO_HUB_STOCK_TARGETS: list[tuple[str, int]] = [("Iron Ore", IRON_ORE_PER_NODE), ("Copper Ore", 20), ("Limestone", 20)]
# Sora 2026-12-19: after Iron Ore hits 400, collect Limestone next (up to 800) before crafting.
LIMESTONE_BEFORE_CRAFTING_TARGET = LIMESTONE_PER_NODE

# Largest single chisel session accepted by the current C++ /api/physical/mine (amount clamped to 50).
MINE_REQUEST_CHUNK = 50
HUB_ACTION_MAX_FAILURES = 5

ALIASES = {
    "iron": "Iron Ore",
    "iron ore": "Iron Ore",
    "copper": "Copper Ore",
    "copper ore": "Copper Ore",
    "limestone": "Limestone",
    "stone": "Limestone",
    "coal": "Coal",
    "ingot": "Iron Ingot",
    "iron ingot": "Iron Ingot",
    "copper ingot": "Copper Ingot",
    "plate": "Iron Plate",
    "iron plate": "Iron Plate",
    "plates": "Iron Plate",
    "iron plates": "Iron Plate",
    "rod": "Iron Rod",
    "iron rod": "Iron Rod",
    "rods": "Iron Rod",
    "iron rods": "Iron Rod",
    "screw": "Screw",
    "screws": "Screw",
    "wire": "Wire",
    "wires": "Wire",
    "cable": "Cable",
    "cables": "Cable",
    "concrete": "Concrete",
}


def normalize_item(text: str) -> str:
    key = re.sub(r"\s+", " ", text.strip().lower())
    return ALIASES.get(key, text.strip().title() if key else "")


def inventory_counts(state: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for stack in (state.get("pioneer") or {}).get("inventory") or []:
        item = canonical_item(stack["item"])  # "Screws" -> "Screw"
        counts[item] = counts.get(item, 0) + int(stack.get("amount", 0))
    return counts


def distance(a: dict[str, float], b: dict[str, float]) -> float:
    return math.dist((a["x"], a["y"], a["z"]), (b["x"], b["y"], b["z"]))


@dataclass
class Task:
    """One thing the agent is working on."""

    kind: str  # acquire | goto | build | dismantle | milestone | status | goal
    item: str = ""
    amount: int = 1
    position: dict[str, float] | None = None
    label: str = ""
    source: str = "auto"  # auto | command
    announce: bool = True
    attempts: int = 0
    # Stack-aligned hand-mining (raw ore tasks): original objective minimum and alignment flag.
    objective_amount: int = 0
    stack_aligned: bool = False
    failures: int = 0


@dataclass
class Planner:
    client: PioneerClient
    llm: LLMClient | None = None
    command_queue: deque[str] = field(default_factory=deque)
    tasks: deque[Task] = field(default_factory=deque)
    active_command: str | None = None
    log: list[str] = field(default_factory=list)
    last_goal: str = ""
    idle_announced: bool = False
    onboarding_announced: bool = False
    temporary_buildings: list[str] = field(default_factory=list)
    # Starter base / HUB placement state
    base_sites: list[dict[str, Any]] = field(default_factory=list)
    base_site_index: int = 0
    base_offsets: list[dict[str, float]] = field(default_factory=list)
    base_offset_index: int = 0
    base_site_attempts: int = 0
    base_setup_blocked: bool = False
    base_site_scouted: bool = False
    base_hub_done_announced: bool = False
    memory: SharedMemory = field(default_factory=SharedMemory)
    scout: ScoutAgent | None = None
    defender: DefenderAgent | None = None
    chat_port: ChatPort = field(default_factory=ChatPort)
    health: HealthAgent | None = None
    last_directive: TopDirective | None = None
    return_to_menu_on_done: bool = False
    on_session_complete: Callable[[], None] | None = None
    session_completed: bool = False
    # Reachable ore-node access (no miner-building pre-step; see agent/ore_access.py)
    ore_access: OreAccessScanner = field(default_factory=OreAccessScanner)
    scanner_ping: ScannerPing = field(default_factory=ScannerPing)
    decisions: DecisionLog = field(default_factory=DecisionLog)
    mining_goal_stack: tuple[str, ...] = MINING_GOAL_STACK
    mining_trace: list[str] = field(default_factory=list)
    _mining_target_id: str | None = None
    _scanned_for_task: int | None = None
    drop_pod_attempts: int = 0
    # Live editable overlay target (Sora) and overlay availability
    live_collection_override: int | None = None
    collection_target_endpoint_missing: bool = False
    collection_target_post_missing: bool = False
    _last_pushed_collection: tuple | None = None
    _overlay_seen_target: int | None = None
    active_collection: dict[str, Any] | None = None
    # Resources whose mining stopped because the inventory was full for them (cleared when space frees)
    full_inventory_resources: set[str] = field(default_factory=set)
    # Depleted surface deposits / 0-gain nodes, and game-time pause/stall detection
    depleted: DepletedTracker = field(default_factory=DepletedTracker)
    game_stall: GameTimeStall = field(default_factory=GameTimeStall)
    _session_node: str | None = None
    _session_item: str | None = None
    _session_have: int = 0
    _session_open: bool = False
    _session_seen_mining: bool = False
    # Tool sequence before mining: equip Xeno-Zapper (clears OS_EquipXenoZapper), then holster (H)
    # so the built-in chisel is used and the weapon is never swung at the node.
    tool_sequence_done: bool = False
    mining_hand_ready: bool = False
    tool_sequence_log: list[str] = field(default_factory=list)
    _pause_interrupted_mining: bool = False
    _believed_mining: bool = False
    # Per-run self-improvement pass (agent/self_improve.py); None disables it (e.g. PIONEER_SELF_IMPROVE=0).
    self_improver: SelfImprover | None = None
    self_improve_startup: str = ""
    # Wall/cliff bounce detector + lateral detour router (agent/wall_detour.py)
    wall_router: WallDetourRouter = field(default_factory=WallDetourRouter)
    _wall_hold_until: float | None = None
    # Defender combat released the chisel E hold; restart it after combat instead of judging depletion
    _combat_interrupted_mining: bool = False
    # Enemy remains pickup right after a kill: the kill encounter, then the remains being grabbed
    _remains_kill: dict[str, Any] | None = None
    _remains_target: dict[str, Any] | None = None
    _remains_ticks: int = 0
    # Forward cylinder-vision berry priority: remembered picked/empty bushes and the bush being picked
    _berry_depleted: DepletedSpots = field(default_factory=DepletedSpots)
    _berry_target: tuple[float, float, float] | None = None
    _berry_ticks: int = 0
    # Sora's manual-input override: resume autopilot after this many seconds without further manual
    # movement/look (even mid-fight); never resumes an explicit /ai pause, /ai stop or api pause.
    manual_resume_idle_s: float = 10.0
    _manual_idle_since: float | None = None
    _manual_pose: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        if self.self_improver is None and self_improve_enabled():
            try:
                self.self_improver = SelfImprover()
            except Exception as exc:  # learning must never stop the agent from playing
                print(f"[learn] self-improvement disabled: {exc!r}", flush=True)
                self.self_improver = None
        if self.scout is None:
            self.scout = ScoutAgent(client=self.client, memory=self.memory)
        if self.health is None:
            self.health = HealthAgent(client=self.client, memory=self.memory, chat_port=self.chat_port)
        if self.defender is None:
            self.defender = DefenderAgent(client=self.client, memory=self.memory)
        if self.self_improver is not None:
            try:
                self.self_improve_startup = self.self_improver.seed_planner(self)
            except Exception as exc:
                self.self_improve_startup = f"[learn] could not apply learned profile: {exc!r}"

    # ----------------------------------------------------------------- helpers
    def say(self, message: str) -> None:
        if getattr(self, "_last_chat_message", None) == message:
            return
        self._last_chat_message = message
        self.log.append(message)
        self.client.chat(message)

    def _enqueue_acquire(self, item: str, amount: int, source: str, objective_amount: int | None = None) -> None:
        item = canonical_item(item)
        self.tasks.append(Task(kind="acquire", item=item, amount=amount, source=source,
                               label=f"get {amount} {item}",
                               objective_amount=int(objective_amount if objective_amount is not None else amount)))

    # ------------------------------------------------ live overlay target sync
    def _apply_overlay_payload(self, payload: Any) -> None:
        parsed = parse_collection_target(payload)
        if not parsed:
            return
        target = parsed.get("target")
        flag = parsed.get("user_edited")
        source = parsed.get("source") or ""
        if flag is False or source == "agent":
            if flag is False and getattr(self, "_override_from_overlay", False):
                if self.live_collection_override is not None:
                    print("[overlay] Sora cleared the live collection target; back to the 100-200 stack rule", flush=True)
                self.live_collection_override = None
                self._override_from_overlay = False
            if flag is False and target:
                self._overlay_seen_target = target
            return
        if not target:
            if flag is True:
                return
            return
        if flag is True or source in ("user", "overlay", "sora", "player"):
            if self.live_collection_override != target:
                print(f"[overlay] live collection target set by Sora: {target}", flush=True)
            self.live_collection_override = int(target)
            self._override_from_overlay = True
            self._overlay_seen_target = int(target)
            return
        # No explicit flag: a value that differs from what the agent last pushed (or last saw) is a user edit.
        baseline = self._last_pushed_collection[2] if self._last_pushed_collection else self._overlay_seen_target
        if baseline is None:
            self._overlay_seen_target = int(target)
            return
        if int(target) != int(baseline):
            print(f"[overlay] live collection target changed on screen: {baseline} -> {target}", flush=True)
            self.live_collection_override = int(target)
        self._overlay_seen_target = int(target)

    def sync_collection_target(self, state: dict[str, Any]) -> None:
        """Read Sora's live overlay target from /api/state (collection_target) or GET /api/collection_target."""
        if "collection_target" in state:
            self._apply_overlay_payload(state.get("collection_target"))
            return
        if self.collection_target_endpoint_missing:
            return
        getter = getattr(self.client, "get_collection_target", None)
        if getter is None:
            self.collection_target_endpoint_missing = True
            return
        try:
            resp = getter()
        except Exception:
            return
        if not isinstance(resp, dict) or resp.get("status_code") in (404, 405, 501) or not resp.get("ok", True):
            self.collection_target_endpoint_missing = True  # overlay not in this C++ build yet
            return
        self._apply_overlay_payload(resp)

    def push_collection_status(self, resource: str, collected: int, target: int,
                               objective_need: int | None = None) -> None:
        """Publish resource / collected / active target for the overlay; ignore 404 until it lands."""
        key = (resource, int(collected), int(target))
        self.active_collection = {"resource": resource, "collected": int(collected), "target": int(target),
                                  "objective_need": objective_need}
        if self.collection_target_post_missing or key == self._last_pushed_collection:
            return
        poster = getattr(self.client, "post_collection_target", None)
        if poster is None:
            self.collection_target_post_missing = True
            return
        try:
            resp = poster(resource, int(collected), int(target), objective_need=objective_need)
        except Exception:
            return
        self._last_pushed_collection = key
        if isinstance(resp, dict) and resp.get("status_code") in (404, 405, 501):
            self.collection_target_post_missing = True

    def _inventory_full_blocked(self, state: dict[str, Any], item: str) -> bool:
        if item not in self.full_inventory_resources:
            return False
        if inventory_can_accept_ore(state, item):
            self.full_inventory_resources.discard(item)
            return False
        return True

    # ---------------------------------------------------------- command parse
    def handle_command(self, text: str) -> None:
        raw = text.strip()
        low = raw.lower()
        self.active_command = raw

        if low in ("pause",):
            self.client.autopilot("pause")
            self.say("Paused.")
            self.active_command = None
            return
        if low in ("resume", "continue"):
            self.client.autopilot("resume")
            self.say("Resuming.")
            self.active_command = None
            return
        if low.startswith("plan-factory") or low.startswith("build-factory"):
            self._handle_factory_command(raw)
            self.active_command = None
            return
        if low in ("stop", "cancel"):
            self.tasks.clear()
            self.command_queue.clear()
            self.client.autopilot("stop")
            self.say("Stopped and paused. Type /ai resume when you want me to continue.")
            self.active_command = None
            return
        if low in ("scout", "explore"):
            self.tasks.append(Task(kind="scout", source="command", label="scout nearby area"))
            return
        if low in ("status", ""):
            self.tasks.append(Task(kind="status", source="command"))
            return

        m = re.match(r"(?:go to|goto|move to|walk to)\s+(.+)", low)
        if m:
            self.tasks.append(Task(kind="goto", item=normalize_item(m.group(1)), source="command",
                                   label=f"go to {m.group(1)}"))
            return
        m = re.match(r"(?:mine|gather|collect|get|harvest|pick up)\s+(?:(\d+)\s+)?(.+)", low)
        if m:
            amount = int(m.group(1) or 10)
            item = normalize_item(m.group(2))
            if item in STACK_MINED_RESOURCES and m.group(1) and amount > MAX_ORE_PER_NODE:
                # Sora explicitly asked for more than two stacks: honour it like an overlay value.
                self.live_collection_override = amount
            self._enqueue_acquire(item, amount, "command")
            return
        m = re.match(r"(?:craft|make|build me|produce)\s+(?:(\d+)\s+)?(.+)", low)
        if m:
            amount = int(m.group(1) or 1)
            item = normalize_item(m.group(2))
            if item in CRAFT_CHAINS:
                self._enqueue_acquire(item, amount, "command")
                return
        m = re.match(r"(?:build|place|construct)\s+(?:a |an |the )?(.+)", low)
        if m and not low.startswith("build me"):
            self.tasks.append(Task(kind="build", item=m.group(1).strip(), source="command",
                                   label=f"build {m.group(1).strip()}"))
            return
        m = re.match(r"(?:dismantle|remove|tear down)\s+(?:the )?(.+)", low)
        if m:
            self.tasks.append(Task(kind="dismantle", item=m.group(1).strip(), source="command"))
            return
        if "milestone" in low or "hub" in low:
            self.tasks.append(Task(kind="goal", source="command", label="work on the HUB milestone"))
            return

        # Free-form: ask the LLM if one is configured.
        if self.llm:
            parsed = self.llm.interpret_command(raw)
            if parsed:
                intent = str(parsed.get("intent", "unknown"))
                target = normalize_item(str(parsed.get("target", "")))
                try:
                    amount = max(1, int(parsed.get("amount", 1)))
                except (TypeError, ValueError):
                    amount = 1
                if intent in ("mine", "craft") and target:
                    self._enqueue_acquire(target, amount if intent == "craft" else max(amount, 1), "command")
                    return
                if intent == "build" and target:
                    self.tasks.append(Task(kind="build", item=target, source="command"))
                    return
                if intent == "move" and target:
                    self.tasks.append(Task(kind="goto", item=target, source="command"))
                    return
                if intent == "milestone":
                    self.tasks.append(Task(kind="goal", source="command"))
                    return
                if intent in ("pause", "resume", "stop", "status"):
                    self.handle_command(intent)
                    return
        self.say(f"Sorry, I didn't understand '{raw}'. Try /ai mine iron, /ai craft 5 iron plate, "
                 "/ai build constructor, /ai milestone, /ai pause, /ai resume, /ai stop.")
        self.active_command = None

    def _resolve_recipe(self, recipe: str, state: dict[str, Any]) -> str | None:
        avail = state.get("available_recipes")
        if not avail:
            return recipe
        target = recipe.removesuffix("_C").lower()
        for r in avail:
            if str(r).removesuffix("_C").lower() == target:
                return str(r)
        return None

    def _recipe_unlocked(self, recipe: str, state: dict[str, Any]) -> bool:
        return self._resolve_recipe(recipe, state) is not None

    def _can_acquire(self, item: str, state: dict[str, Any], _seen: set[str] | None = None) -> bool:
        item = normalize_item(item)
        if item in RAW_RESOURCES or self._find_node(state, item):
            return True
        if item in CRAFT_CHAINS:
            seen = set(_seen or ())
            if item in seen:
                return False
            seen.add(item)
            recipe, ingredients, _ = CRAFT_CHAINS[item]
            if not self._recipe_unlocked(recipe, state):
                return False
            return all(self._can_acquire(ing, state, seen) for ing in ingredients)
        return False

    def _has_hub(self, state: dict[str, Any]) -> bool:
        if "has_hub" in state:
            return bool(state["has_hub"])
        hub = state.get("hub") or {}
        if "placed" in hub:
            return bool(hub["placed"])
        return True

    # --------------------------------------------------------- autonomous goal
    # Goal stack (highest first), see agent/objectives.py PRIORITY_RULES:
    #   P0 survival (health/defense, handled in step)  P1 Sora's commands (handled in step)
    #   P2 onboarding objectives while the HUB is not placed / onboarding incomplete
    #   P3 active HUB milestone  P4 select next milestone  P5 Space Elevator
    #   P6 general resource gathering (Iron > Copper > Limestone last resort)
    def plan_autonomous(self, state: dict[str, Any]) -> None:
        snap = ObjectiveSnapshot.from_state(state)
        inv = inventory_counts(state)

        if not snap.has_hub:
            self._plan_onboarding(state, inv, snap)
            return

        if self._plan_active_milestone(state, inv, snap, rule="P3 active HUB milestone"):
            return

        available = snap.available_milestones
        if available:
            choice = sorted(available, key=lambda m: int(m.get("tier", 0)))[0]
            name = choice.get("name") or choice.get("class", "")
            self.decisions.record("P4 select next milestone", f"select {name}",
                                  "no active milestone; pick the lowest-tier available milestone at the HUB terminal", snap)
            self.tasks.append(Task(kind="milestone", item="select:" + name, position=None,
                                   label=name, source="auto"))
            return

        phase = state.get("space_elevator") or {}
        phase_remaining = [c for c in phase.get("remaining_cost") or [] if int(c.get("remaining", 0)) > 0]
        if phase_remaining:
            for c in order_objective_costs(phase_remaining, amount_key="remaining"):
                if self._can_acquire(c["item"], state):
                    goal = f"space elevator:{c['item']}"
                    if self.last_goal != goal:
                        self.say(f"Space Elevator phase still needs {c['remaining']} {c['item']}. I'll gather materials for it.")
                        self.last_goal = goal
                    self.decisions.record("P5 Space Elevator", f"get {c['item']}",
                                          "phase cost ordered by raw ore Iron > Copper > Limestone", snap)
                    item = canonical_item(c["item"])
                    if item in STACK_MINED_RESOURCES and self._inventory_full_blocked(state, item):
                        continue
                    need_total = inv.get(item, 0) + int(c["remaining"])  # absolute inventory target
                    self._enqueue_acquire(item, need_total, "auto", objective_amount=need_total)
                    self.tasks[-1].announce = False
                    return

        self._plan_general_gathering(state, snap)

    def _plan_active_milestone(self, state: dict[str, Any], inv: dict[str, int], snap: ObjectiveSnapshot,
                               rule: str) -> bool:
        """Work the active HUB milestone. Returns True if a task was queued."""
        active = snap.active_milestone
        if not active:
            return False
        remaining = [c for c in snap.remaining_cost if int(c.get("amount", 0)) > 0]
        if snap.paid_off or not remaining:
            if not snap.has_hub:
                return False
            self.decisions.record(rule, f"launch {active}", "active milestone is paid off; launch it at the HUB terminal", snap)
            self.tasks.append(Task(kind="milestone", item="launch", source="auto", label=f"launch {active}"))
            return True

        queued_pay = False
        if snap.has_hub and any(inv.get(c["item"], 0) > 0 for c in remaining):
            self.tasks.append(Task(kind="milestone", item="pay", source="auto",
                                   label=f"pay into {active}", announce=False))
            queued_pay = True

        # Dependency order: Iron-derived costs first, Copper-derived second, Concrete/Limestone last.
        ordered = order_objective_costs(remaining)
        skipped: list[str] = []
        for c in ordered:
            c_item = canonical_item(c["item"])
            need = int(c["amount"]) - inv.get(c_item, 0)
            if need <= 0 or not self._can_acquire(c_item, state):
                continue
            if c_item in STACK_MINED_RESOURCES and self._inventory_full_blocked(state, c_item):
                skipped.append(f"{c_item} (inventory full for it)")
                continue
            raw = self._raw_requirements(c_item)
            if raw and not any(self.ore_access.select(state, r).node for r in raw):
                skipped.append(f"{c_item} (no reachable {'/'.join(raw)} node)")
                continue
            goal = f"milestone {active}:{c_item}"
            if self.last_goal != goal:
                self.say(f"Working on milestone {active}: next I need {need} {c_item}.")
                self.last_goal = goal
            self.decisions.record(
                rule, f"get {c_item}",
                f"milestone {active} still needs {need} {c_item} (from {raw_source(c_item)}); "
                "objective costs ordered Iron > Copper > Limestone/Concrete"
                + ("; skipped earlier: " + ", ".join(skipped) if skipped else ""),
                snap, order=[o["item"] for o in ordered])
            # Absolute inventory target (have + still needed). The old min(need, 20) was an absolute
            # target too, so once >= 20 were held the task finished instantly and looped forever (C1).
            need_total = inv.get(c_item, 0) + need
            self._enqueue_acquire(c_item, need_total, "auto", objective_amount=need_total)
            self.tasks[-1].announce = False
            return True
        if queued_pay:
            self.decisions.record(rule, f"pay into {active}", "carrying items the active milestone needs", snap)
            return True
        return False

    def _raw_requirements(self, item: str) -> list[str]:
        """Raw ores an item ultimately needs (leaf resources of the craft chain)."""
        item = normalize_item(item)
        if item in RAW_RESOURCES:
            return [item]
        if item in CRAFT_CHAINS:
            out: list[str] = []
            for ing in CRAFT_CHAINS[item][1]:
                for r in self._raw_requirements(ing):
                    if r not in out:
                        out.append(r)
            return out
        return []

    def _plan_onboarding(self, state: dict[str, Any], inv: dict[str, int], snap: ObjectiveSnapshot) -> None:
        """No HUB placed: follow the onboarding objectives in game order, then the active milestone."""
        step = snap.onboarding_step
        action = ONBOARDING_ACTIONS.get(step, ("unmapped", "unknown"))[1]
        hub_recipe = self._resolve_recipe("Recipe_TradingPost", state)

        # Sora 2026-12-19: after Iron 400 + Limestone 800, set up the base (scout a smart starter spot
        # and place the HUB with the Build Gun) instead of a standalone Craft Bench. Handled below,
        # after the Iron / Limestone gathering steps.
        hub_parts_in_hand = inv.get("HUB Parts", 0) > 0 and bool(hub_recipe)
        # OS_DismantleDropPod: dismantle the drop pod with the Build Gun to get HUB Parts.
        if action == "dismantle_drop_pod" or (step in ("OS_BuildHub",) and inv.get("HUB Parts", 0) == 0):
            pod = self._find_drop_pod(state)
            if pod and self.drop_pod_attempts < 5:
                self.drop_pod_attempts += 1
                self.decisions.record("P2 onboarding", "dismantle drop pod",
                                      f"onboarding {step}: dismantle {pod['id']} with the Build Gun for HUB Parts", snap)
                self.tasks.append(Task(kind="dismantle_pod", item=str(pod["id"]), position=pod.get("position"),
                                       source="auto", label="dismantle drop pod"))
                return

        if not self.onboarding_announced:
            self.say(f"No HUB is placed yet (onboarding: {step}). I'll follow the onboarding objectives and gather what they need.")
            self.onboarding_announced = True

        # OS_PickupIronOre and every earlier step: the next material objective is Iron Ore.
        # OS_EquipXenoZapper has no equip route in the mod API; the Xeno-Zapper is equipped by the
        # player/game, so record that and continue to the Iron Ore objective instead of stalling.
        if action in ("mine_iron", "equip_xeno_zapper", "wait", "dismantle_drop_pod", "unknown"):
            iron_target = dict(NO_HUB_STOCK_TARGETS)["Iron Ore"]
            if (inv.get("Iron Ore", 0) < iron_target and self.ore_access.select(state, "Iron Ore").node
                    and not self._inventory_full_blocked(state, "Iron Ore")):
                stack_target = aligned_gather_target("Iron Ore", iron_target, self.live_collection_override, state)
                self.decisions.record("P2 onboarding", "get Iron Ore",
                                      f"onboarding {step} ({action}): Iron Ore is the onboarding resource; "
                                      f"have {inv.get('Iron Ore', 0)}/{iron_target}. Scan reachable Iron nodes and "
                                      f"chisel-mine to the stack target {stack_target} "
                                      f"({MIN_ORE_PER_NODE}-{MAX_ORE_PER_NODE} rule"
                                      + (", Sora's live overlay target" if self.live_collection_override else "") + ")",
                                      snap)
                self._enqueue_acquire("Iron Ore", iron_target, "auto")
                self.tasks[-1].announce = False
                return

        # Sora 2026-12-19: "I have to collect the limestone next, and then we can craft."
        # Once Iron Ore has reached its onboarding target (400), gather Limestone next (up to the
        # 800 Limestone per-node cap, inventory free-slot safety stop respected) BEFORE the active
        # milestone switches to crafting Iron Plate / Iron Rod / Iron Ingot / Concrete.
        if self._plan_limestone_before_crafting(state, inv, snap, step):
            return

        # Sora 2026-12-19: "it needs to find a good place to set up a base. not a crafter."
        # No HUB yet: once the pre-crafting mining targets are met, scout a starter base site and
        # place the HUB there with the Build Gun (the HUB brings its own Craft Bench). Never place a
        # standalone Craft Bench before the HUB exists.
        # Base setup only once the pre-crafting mining targets are met (Iron Ore 400, then Limestone),
        # whatever the onboarding step says.
        iron_target = dict(NO_HUB_STOCK_TARGETS)["Iron Ore"]
        if (not self.base_setup_blocked and inv.get("Iron Ore", 0) < iron_target
                and self.ore_access.select(state, "Iron Ore").node
                and not self._inventory_full_blocked(state, "Iron Ore")):
            self.decisions.record("P2 onboarding", "get Iron Ore",
                                  f"onboarding {step}: Iron Ore {inv.get('Iron Ore', 0)}/{iron_target} before base setup",
                                  snap)
            self._enqueue_acquire("Iron Ore", iron_target, "auto")
            self.tasks[-1].announce = False
            return
        if not self.base_setup_blocked:
            self._queue_base_setup(state, inv, snap, step, hub_parts_in_hand)
            return

        # Base setup gave up (no valid spot). Do not fall back to a standalone Craft Bench.
        if self.last_goal != "base:blocked":
            self.say("I couldn't find a valid spot to place the HUB yet; I'll wait for instructions.")
            self.last_goal = "base:blocked"
        return

    def _limestone_gather_node(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """Nearest reachable, accessible permanent Limestone node (surface deposits are skipped:
        they run out after a few hits, see mining_recovery.is_surface_deposit)."""
        pioneer_pos = (state.get("pioneer") or {}).get("position")
        nodes: list[dict[str, Any]] = list(state.get("resource_nodes") or [])
        seen = {str(n.get("id")) for n in nodes}
        for n in self._memory_nodes():
            if str(n.get("id")) not in seen:
                nodes.append(n)
                seen.add(str(n.get("id")))
        gt = self._game_time(state)
        ok = [n for n in self.ore_access.accessible_nodes(nodes, "Limestone", pioneer_pos)
              if not is_surface_deposit(n.get("id")) and not self.depleted.is_skipped(n.get("id"), gt)]
        ranked = self.ore_access.rank(ok, pioneer_pos)
        return ranked[0] if ranked else None

    def _plan_limestone_before_crafting(self, state: dict[str, Any], inv: dict[str, int],
                                        snap: ObjectiveSnapshot, step: str) -> bool:
        """Iron (400) -> Limestone (800) -> crafting. Returns True if a Limestone task was queued.

        Only applies once Iron Ore reached its onboarding target; before that Iron stays first.
        Stops queueing Limestone when it reaches 800, when the inventory cannot take more Limestone
        (free-slot safety stop), when a previous search found no reachable Limestone node, or when
        no reachable permanent Limestone node exists, so crafting is never blocked forever.
        """
        iron_target = dict(NO_HUB_STOCK_TARGETS)["Iron Ore"]
        if inv.get("Iron Ore", 0) < iron_target:
            return False
        lime_target = LIMESTONE_BEFORE_CRAFTING_TARGET
        have = inv.get("Limestone", 0)
        if have >= lime_target or getattr(self, "limestone_before_crafting_done", False):
            return False
        if self._inventory_full_blocked(state, "Limestone"):
            return False
        node = self._limestone_gather_node(state)
        if node is None:
            self.limestone_before_crafting_done = True
            self.decisions.record("P2 onboarding (Iron -> Limestone -> crafting)", "skip Limestone",
                                  f"Iron Ore {inv.get('Iron Ore', 0)}/{iron_target} but no reachable permanent "
                                  f"Limestone node; continue to crafting", snap)
            return False
        stack_target = aligned_gather_target("Limestone", lime_target, self.live_collection_override, state)
        goal = "onboarding:limestone_before_crafting"
        if self.last_goal != goal:
            self.say(f"Iron Ore is at {inv.get('Iron Ore', 0)}. Next I'll collect Limestone up to {lime_target} "
                     f"before crafting.")
            self.last_goal = goal
        self.decisions.record(
            "P2 onboarding (Iron -> Limestone -> crafting)", "get Limestone",
            f"onboarding {step}: Iron Ore {inv.get('Iron Ore', 0)}/{iron_target} reached; Sora wants Limestone "
            f"collected next, before crafting. Limestone {have}/{lime_target}; nearest reachable Limestone node "
            f"{node.get('id')}. Mine to stack target {stack_target} (Limestone cap {LIMESTONE_PER_NODE}, "
            "inventory free-slot safety stop applies)",
            snap, node_id=node.get("id"))
        self._enqueue_acquire("Limestone", lime_target, "auto")
        self.tasks[-1].announce = False
        return True

    def _find_drop_pod(self, state: dict[str, Any]) -> dict[str, Any] | None:
        for b in state.get("buildings") or []:
            text = (str(b.get("type", "")) + " " + str(b.get("id", ""))).lower()
            if "droppod" in text.replace("_", "") or "startingpod" in text.replace("_", ""):
                return b
        return None

    def _plan_no_hub_fallback(self, state: dict[str, Any], inv: dict[str, int],
                              snap: ObjectiveSnapshot | None = None) -> None:
        """Early-onboarding fallback before the HUB exists.

        Queue the first basic resource that is STILL below its stock target and has a REACHABLE node,
        in hardcoded order Iron Ore > Copper Ore > Limestone (Limestone last resort only).
        If every basic stock target is already met (or no reachable node can supply the missing one),
        send the Scout out to an unexplored frontier waypoint instead of re-queueing a task
        that is already satisfied (which used to loop forever doing nothing).
        """
        missing_without_node: list[str] = []
        for item, target in NO_HUB_STOCK_TARGETS:  # already ordered Iron, Copper, Limestone
            have = inv.get(item, 0)
            if have >= target:
                continue
            if self._inventory_full_blocked(state, item):
                missing_without_node.append(f"{item} (inventory full)")
                continue
            if self.ore_access.select(state, item).node:
                self._enqueue_acquire(item, target, "auto")
                self.tasks[-1].announce = False
                stack_target = aligned_gather_target(item, target, self.live_collection_override, state)
                self.decisions.record("P6 early stock (Iron > Copper > Limestone)", f"get {item}",
                                      f"{item} {have}/{target} and a reachable {item} node exists; "
                                      f"mining to stack target {stack_target}", snap)
                return
            missing_without_node.append(item)

        self.tasks.append(Task(kind="scout", source="auto", announce=False, label="scout frontier"))
        reason = (
            "basic stocks met (" + ", ".join(f"{i} {inv.get(i, 0)}" for i, _ in NO_HUB_STOCK_TARGETS) + ")"
            if not missing_without_node
            else "no reachable node for " + ", ".join(missing_without_node)
        )
        self.decisions.record("P6 early stock", "scout frontier", reason, snap)
        if self.last_goal != "nohub:scout":
            print(f"[plan] no HUB: {reason} -> scout frontier", flush=True)
            self.last_goal = "nohub:scout"

    def _plan_general_gathering(self, state: dict[str, Any], snap: ObjectiveSnapshot) -> None:
        """P6: plain resource gathering, only when no objective is available.

        Free choice is ordered Iron Ore > Copper Ore > Limestone (last resort only).
        """
        choice = self.ore_access.select(state, None)
        if not choice.node:
            if state.get("resource_nodes"):
                self.tasks.append(Task(kind="scout", source="auto", announce=False, label="scout frontier"))
            self.decisions.record("P6 general gathering", "scout frontier", choice.reason, snap)
            return
        if not self.idle_announced:
            self.say("No milestone is available right now, so I'll gather some nearby resources.")
            self.idle_announced = True
        self.decisions.record("P6 general gathering", f"get {choice.resource}", choice.reason, snap,
                              node_id=choice.node.get("id"))
        self._enqueue_acquire(choice.resource, 10, "auto")
        self.tasks[-1].announce = False

    # ---------------------------------------- temporary structure recycling
    def _has_queued_craft(self) -> bool:
        for t in list(self.tasks)[1:]:
            if t.kind == "acquire" and t.item in CRAFT_CHAINS:
                return True
        return False

    def recycle_temporary_buildings(self, state: dict[str, Any]) -> bool:
        """Dismantle temporary structures placed by the agent (e.g. field Craft Bench) using the Build Gun.

        Never touches permanent factory buildings or player-built structures outside self.temporary_buildings.
        Returns True when all temporary buildings have been recycled.
        """
        if not self.temporary_buildings:
            return True
        remaining: list[str] = []
        pioneer_pos = (state.get("pioneer") or {}).get("position") or {"x": 0.0, "y": 0.0, "z": 0.0}
        buildings_by_id = {str(b.get("id")): b for b in (state.get("buildings") or [])}

        for bid in list(self.temporary_buildings):
            binfo = buildings_by_id.get(bid)
            if binfo and binfo.get("position"):
                if not self._approach_position(state, binfo["position"], BUILD_GUN_REACH_CM):
                    remaining.append(bid)
                    continue
            res = self.client.dismantle(building_id=bid)
            data = res.get("data") or {}
            if res.get("ok") and data.get("needs_move") and data.get("position"):
                self._approach_position(state, data["position"], BUILD_GUN_REACH_CM)
                remaining.append(bid)
                continue
            # If dismantled (or already gone 404), stop tracking it.
            if not res.get("ok") and res.get("status_code") not in (404,):
                remaining.append(bid)
        self.temporary_buildings = remaining
        return len(self.temporary_buildings) == 0

    def _ensure_workbench(self, state: dict[str, Any], inv: dict[str, int]) -> str:
        """Ensure the pioneer is standing at a Craft Bench (<= 400cm).

        Returns:
          - "ready": within 400cm of a Craft Bench
          - "moving": walking toward a Craft Bench or just placed a temporary one
          - "unavailable": no Craft Bench exists and missing materials to build one
        """
        wb = state.get("nearest_workbench")
        if wb and float(wb.get("distance", 1e9)) <= WORKBENCH_REACH_CM:
            return "ready"

        # If a workbench is within easy walking distance, walk to it.
        if wb and float(wb.get("distance", 1e9)) <= WORKBENCH_EASY_WALK_CM and wb.get("position"):
            self._approach_position(state, wb["position"], WORKBENCH_REACH_CM - 40.0)
            return "moving"

        # Otherwise try placing a temporary field Craft Bench with the real Build Gun.
        # Sora 2026-12-19: "not a crafter" - never place a standalone Craft Bench before the HUB;
        # the HUB itself provides the built-in Craft Bench.
        if not state.get("has_hub", False):
            return "unavailable"
        wb_recipe = self._resolve_recipe("Recipe_WorkBench", state)
        has_mats = all(inv.get(item, 0) >= amt for item, amt in WORKBENCH_COST.items())
        if wb_recipe and has_mats:
            pioneer_pos = (state.get("pioneer") or {}).get("position") or {"x": 0.0, "y": 0.0, "z": 0.0}
            place_pos = {
                "x": float(pioneer_pos.get("x", 0.0)) + 220.0,
                "y": float(pioneer_pos.get("y", 0.0)),
                "z": float(pioneer_pos.get("z", 0.0)),
            }
            res = self.client.build(wb_recipe, position=place_pos)
            if res.get("ok") and not (res.get("data") or {}).get("needs_move"):
                bid = str((res.get("data") or {}).get("id", ""))
                if bid:
                    self.temporary_buildings.append(bid)
                return "moving"

        # Fall back to walking to a distant workbench if one exists.
        if wb and wb.get("position"):
            self._approach_position(state, wb["position"], WORKBENCH_REACH_CM - 40.0)
            return "moving"

        return "unavailable"

    # ------------------------------------------------------ starter base / HUB
    BASE_SITE_ARRIVE_CM = 700.0
    BASE_BUILD_ATTEMPTS_PER_SITE = 25
    BASE_MAX_SITES = 4

    def _learned_profile(self) -> dict[str, Any]:
        imp = self.self_improver
        return imp.profile if imp is not None and isinstance(getattr(imp, "profile", None), dict) else {}

    def _remember_base_site(self, key: str, entry: dict[str, Any]) -> None:
        """Record site evaluations / failed spots / chosen HUB site in learned_profile.json."""
        imp = self.self_improver
        if imp is None:
            return
        try:
            import copy
            for prof in (imp.profile, getattr(imp, "_base_profile", None)):
                if not isinstance(prof, dict):
                    continue
                bs = prof.setdefault("base_sites", {})
                if key in ("chosen_site", "hub_placed", "scouted_site"):
                    bs[key] = copy.deepcopy(entry)
                else:
                    lst = bs.setdefault(key, [])
                    lst.append(copy.deepcopy(entry))
                    del lst[:-40]
            imp.save_profile()
        except Exception as exc:  # learning must never stop play
            print(f"[base] could not record base site: {exc!r}", flush=True)

    def _queue_base_setup(self, state: dict[str, Any], inv: dict[str, int], snap: ObjectiveSnapshot,
                          step: str, hub_parts_in_hand: bool) -> None:
        parts = inv.get("HUB Parts", 0)
        if self.base_site_scouted and parts <= 0:
            if self.last_goal != "base:scouted":
                self.say("I'm at the starter base spot I picked, but I don't have HUB Parts to place the HUB.")
                self.last_goal = "base:scouted"
            return
        self.tasks.append(Task(kind="setup_base", item="Recipe_TradingPost", source="auto",
                               label="set up base (HUB)", announce=False))
        self.decisions.record(
            "P2 base setup (no standalone Craft Bench)", "set up base (HUB)",
            f"onboarding {step}: no HUB placed; pre-crafting mining done (Iron Ore {inv.get('Iron Ore', 0)}, "
            f"Limestone {inv.get('Limestone', 0)}). Scout a smart starter spot near the local Iron/Limestone/"
            f"Copper nodes and " + ("place the HUB with the Build Gun (HUB Parts in hand)" if hub_parts_in_hand
                                    else f"check the spot; HUB Parts in inventory: {parts}"),
            snap)

    def _pick_base_sites(self, state: dict[str, Any]) -> None:
        sites = rank_base_sites(state, self._learned_profile(), top=self.BASE_MAX_SITES + 1)
        self.base_sites = sites
        self.base_site_index = 0
        if not sites:
            return
        print("[base] candidate starter base sites (best first):", flush=True)
        for i, s in enumerate(sites):
            print(f"[base]   #{i + 1} {format_site(s)}", flush=True)
        best = sites[0]
        c = best.get("cluster_center", {})
        print(f"[base] cluster centre ({c.get('x', 0):.0f},{c.get('y', 0):.0f}) from nodes {best.get('core_nodes')}; "
              f"chosen #{1} {format_site(best)}", flush=True)
        self._remember_base_site("evaluations", {
            "at_game_s": state.get("game_time_seconds"),
            "candidates": [{"position": s["position"], "score": s["score"], "breakdown": s["breakdown"]}
                           for s in sites],
            "chosen": best["position"],
        })
        self._remember_base_site("chosen_site", best["position"])
        b = best["breakdown"]
        dists = ", ".join(f"{k.split()[0]} {v:.0f} m" for k, v in b["dist_m"].items())
        self.say(f"I picked a starter base spot at ({best['position']['x']:.0f}, {best['position']['y']:.0f}): "
                 f"central to the nearby nodes ({dists}), {b['node_clearance_m']:.0f} m clear of node pads, "
                 f"elevation within {b['elevation_diff_m']:.1f} m of them. Walking there now.")

    def _start_site_offsets(self) -> None:
        site = self.base_sites[self.base_site_index]["position"]
        self.base_offsets = placement_offsets(site)
        self.base_offset_index = 0
        self.base_site_attempts = 0

    def _next_base_spot(self, state: dict[str, Any], why: str, spot: dict[str, float]) -> bool:
        """Current spot failed: remember it and move to the next offset / next candidate site."""
        self._remember_base_site("failed_spots", {"x": round(spot["x"]), "y": round(spot["y"]),
                                                 "z": round(spot.get("z", 0.0)), "reason": why[:200]})
        print(f"[base] spot ({spot['x']:.0f},{spot['y']:.0f}) rejected: {why}", flush=True)
        self.base_offset_index += 1
        if self.base_offset_index < len(self.base_offsets):
            return False
        self.base_site_index += 1
        if self.base_site_index < len(self.base_sites):
            print(f"[base] trying next candidate site #{self.base_site_index + 1} "
                  f"{format_site(self.base_sites[self.base_site_index])}", flush=True)
            self._start_site_offsets()
            return False
        self.base_setup_blocked = True
        self.say("I tried the nearby spots but the Build Gun wouldn't place the HUB anywhere valid.")
        return True

    def _run_setup_base(self, task: Task, state: dict[str, Any], inv: dict[str, int]) -> bool:
        if state.get("has_hub") or (state.get("hub") or {}).get("placed"):
            if not self.base_hub_done_announced:
                self.say("The HUB is already placed, so I won't build another one.")
                self.base_hub_done_announced = True
            return True
        if task.attempts > 400:
            self.base_setup_blocked = True
            self.say("Setting up the base is taking too long; I'll stop and wait for instructions.")
            return True
        if not self.base_sites:
            self._pick_base_sites(state)
            if not self.base_sites:
                self.base_setup_blocked = True
                self.say("I don't know any nearby Iron, Limestone or Copper nodes to place the base near.")
                return True
            self._start_site_offsets()

        spot = self.base_offsets[self.base_offset_index]
        here = (state.get("pioneer") or {}).get("position") or {}
        dxy = math.hypot(float(here.get("x", 0.0)) - spot["x"], float(here.get("y", 0.0)) - spot["y"])
        if dxy > self.BASE_SITE_ARRIVE_CM:
            self._approach_position(state, spot, self.BASE_SITE_ARRIVE_CM)
            return False

        site = self.base_sites[self.base_site_index]["position"]
        if inv.get("HUB Parts", 0) <= 0:
            # Cannot place the HUB without HUB Parts; never inject them. Remember the scouted spot.
            self.base_site_scouted = True
            self._remember_base_site("scouted_site", {"position": site, "standing_at": {
                k: round(float(here.get(k, 0.0))) for k in ("x", "y", "z")}, "hub_parts": 0})
            if self.last_goal != "base:no_parts":
                self.say("I'm at the starter base spot, but I don't have HUB Parts in my inventory, "
                         "so I can't place the HUB yet.")
                self.last_goal = "base:no_parts"
            print(f"[base] at starter base spot ({spot['x']:.0f},{spot['y']:.0f}); no HUB Parts in inventory "
                  f"(onboarding {state.get('onboarding_step')}), HUB not placed", flush=True)
            return True

        recipe = self._resolve_recipe("Recipe_TradingPost", state) or "Recipe_TradingPost"
        yaw = 0.0
        prev = self.client.build(recipe, position=spot, yaw=yaw, preview_only=True)
        if prev.get("ok") and (prev.get("data") or {}).get("needs_move"):
            pos = (prev.get("data") or {}).get("position") or spot
            self._approach_position(state, pos, BUILD_GUN_REACH_CM)
            return False
        if not prev.get("ok"):
            err = str(prev.get("error") or prev.get("message") or "preview failed")
            if "Missing" in err:
                self.say(f"I can't place the HUB: {err}")
                return True
            if "not ready" in err or "not available" in err:
                self.base_site_attempts += 1
                return self.base_site_attempts > self.BASE_BUILD_ATTEMPTS_PER_SITE
            return self._next_base_spot(state, err, spot)

        res = self.client.build(recipe, position=spot, yaw=yaw, preview_only=False)
        if res.get("ok") and (res.get("data") or {}).get("needs_move"):
            return False
        if not res.get("ok"):
            err = str(res.get("error") or res.get("message") or "placement failed")
            return self._next_base_spot(state, err, spot)
        placed = (res.get("data") or {}).get("position") or spot
        self._remember_base_site("hub_placed", {k: round(float(placed.get(k, 0.0))) for k in ("x", "y", "z")})
        print(f"[base] HUB placed with the Build Gun at ({placed.get('x', 0):.0f},{placed.get('y', 0):.0f},"
              f"{placed.get('z', 0):.0f})", flush=True)
        self.say("I placed the HUB at the starter base spot with the Build Gun.")
        return True

    # -------------------------------------------------------------- task steps
    def run_task(self, task: Task, state: dict[str, Any]) -> bool:
        """Execute one step of a task. Returns True when the task is finished."""
        task.attempts += 1
        stack_mining = task.kind == "acquire" and task.item in STACK_MINED_RESOURCES
        if task.attempts > 80 and not stack_mining and task.kind != "setup_base":
            # Stack mining is bounded by the stack target / capacity / depletion checks instead:
            # 80 ticks (~2 min) is shorter than one 200-400 ore visit (live: gave up at 186/200).
            self.say(f"I'm giving up on: {task.label or task.kind}.")
            return True
        inv = inventory_counts(state)

        if task.kind == "scout":
            assert self.scout is not None
            wp = self.scout.next_exploration_waypoint()
            if not wp:
                self.say("Nearby sectors are already mapped.")
                return True
            if getattr(self, "_last_scout_wp", None) != (round(wp["x"]), round(wp["y"])):
                self._last_scout_wp = (round(wp["x"]), round(wp["y"]))
                print(f"[scout] walking to frontier waypoint ({wp['x']:.0f}, {wp['y']:.0f}, {wp['z']:.0f})", flush=True)
            if self._approach_position(state, wp, 300.0):
                summary = self.memory.summary()
                self.say(f"Scouted sector ({summary['explored_sectors']} sectors, {summary['discovered_nodes']} nodes mapped).")
                return True
            return False

        if task.kind == "status":
            hub = state.get("hub") or {}
            mv = (state.get("movement") or {}).get("status", "idle")
            paused = "paused" if state.get("autopilot_paused") else "running"
            self.say(f"Status: {paused}, movement {mv}, milestone {hub.get('active_milestone') or 'none'}.")
            return True

        if task.kind == "milestone":
            if not self._has_hub(state):
                self.say("HUB is not placed yet.")
                return True
            hub_pos = state.get("hub_position")
            if hub_pos and not self._approach_position(state, hub_pos, HUB_REACH_CM):
                return False
            if task.item == "pay":
                res = self.client.milestone("pay")
                if res.get("ok") and (res.get("data") or {}).get("needs_move"):
                    pos = (res.get("data") or {}).get("position")
                    if pos:
                        self._approach_position(state, pos, HUB_REACH_CM)
                    return False
                return self._hub_action_result(task, res, "pay into the milestone")
            if task.item == "launch":
                res = self.client.milestone("launch")
                if res.get("ok") and (res.get("data") or {}).get("needs_move"):
                    pos = (res.get("data") or {}).get("position")
                    if pos:
                        self._approach_position(state, pos, HUB_REACH_CM)
                    return False
                done = self._hub_action_result(task, res, "launch the milestone")
                if res.get("ok"):
                    self.say(res.get("message", "Milestone launched."))
                    self.last_goal = ""
                    self.idle_announced = False
                return done
            if task.item.startswith("select:"):
                name = task.item.split(":", 1)[1]
                res = self.client.milestone("select", name)
                if res.get("ok") and (res.get("data") or {}).get("needs_move"):
                    pos = (res.get("data") or {}).get("position")
                    if pos:
                        self._approach_position(state, pos, HUB_REACH_CM)
                    return False
                done = self._hub_action_result(task, res, f"select milestone {name}")
                if res.get("ok"):
                    self.say(f"Selected milestone {name}.")
                return done
            return True

        if task.kind == "goto":
            node = self.ore_access.select(state, task.item).node or self._find_node(state, task.item)
            if not node:
                self.say(f"I can't find {task.item} nearby.")
                return True
            return self._approach(state, node)

        if task.kind == "setup_base":
            return self._run_setup_base(task, state, inv)

        if task.kind == "build":
            if task.position and not self._approach_position(state, task.position, BUILD_GUN_REACH_CM):
                return False
            res = self.client.build(task.item, position=task.position)
            if res.get("ok") and (res.get("data") or {}).get("needs_move"):
                pos = (res.get("data") or {}).get("position")
                if pos:
                    self._approach_position(state, pos, BUILD_GUN_REACH_CM)
                return False
            self.say(res.get("message") or res.get("error") or "Build attempted.")
            return self._hub_action_result(task, res, f"build {task.label or task.item}", announce=False)

        if task.kind == "dismantle":
            res = self.client.dismantle(building_type=task.item)
            if res.get("ok") and (res.get("data") or {}).get("needs_move"):
                pos = (res.get("data") or {}).get("position")
                if pos:
                    self._approach_position(state, pos, BUILD_GUN_REACH_CM)
                return False
            self.say(res.get("message") or res.get("error") or "Dismantle attempted.")
            return self._hub_action_result(task, res, f"dismantle {task.item}", announce=False)

        if task.kind == "goal":
            self.plan_autonomous(state)
            return True

        if task.kind == "dismantle_pod":
            if task.position and not self._approach_position(state, task.position, BUILD_GUN_REACH_CM):
                return False
            res = self.client.dismantle(building_id=task.item)
            if res.get("ok") and (res.get("data") or {}).get("needs_move"):
                pos = (res.get("data") or {}).get("position")
                if pos:
                    self._approach_position(state, pos, BUILD_GUN_REACH_CM)
                return False
            return self._hub_action_result(task, res, "dismantle the drop pod")

        if task.kind == "acquire" and task.item in STACK_MINED_RESOURCES:
            return self._run_stack_mining_task(task, state, inv)

        if task.kind == "acquire":
            have = inv.get(task.item, 0)
            if have >= task.amount:
                if self.temporary_buildings and not self._has_queued_craft():
                    if not self.recycle_temporary_buildings(state):
                        return False
                if task.source == "command" and task.announce:
                    self.say(f"Done: you have {have} {task.item}.")
                return True
            need = task.amount - have

            if task.item in RAW_RESOURCES or self._find_node(state, task.item):
                return self._mine_raw_resource(task, state, need)

            if task.item in CRAFT_CHAINS:
                recipe, ingredients, per_craft = CRAFT_CHAINS[task.item]
                crafts = max(1, math.ceil(need / per_craft))
                missing = {ing: n * crafts - inv.get(ing, 0) for ing, n in ingredients.items()
                           if inv.get(ing, 0) < n * crafts}
                if missing:
                    for ing, short in reversed(list(missing.items())):
                        self.tasks.appendleft(Task(kind="acquire", item=ing, amount=inv.get(ing, 0) + short,
                                                   source="auto", announce=False, label=f"get {ing}"))
                    return False

                wb_status = self._ensure_workbench(state, inv)
                if wb_status == "moving":
                    return False
                if wb_status == "unavailable":
                    if not state.get("has_hub", False):
                        self.say("The HUB isn't placed yet, so there's no Craft Bench. I'll set up the HUB base first "
                         "instead of building a standalone Craft Bench.")
                    else:
                        self.say(f"No Craft Bench is placed and I need 3 Iron Plate and 3 Iron Rod to build a temporary one.")
                    return True

                resolved = self._resolve_recipe(recipe, state) or recipe
                res = self.client.craft(resolved, crafts)
                if res.get("ok") and (res.get("data") or {}).get("needs_move"):
                    pos = (res.get("data") or {}).get("position")
                    if pos:
                        self._approach_position(state, pos, WORKBENCH_REACH_CM - 40.0)
                    return False
                if not res.get("ok"):
                    self.say(f"Couldn't craft {task.item}: {res.get('error', 'unknown error')}")
                    return True
                return False

            self.say(f"I don't know how to get {task.item} yet.")
            return True

        return True

    def _hub_action_result(self, task: Task, res: dict[str, Any], what: str, announce: bool = True) -> bool:
        """H4: a HUB/build action only counts as done when the API reports success.

        On failure, record it and retry on later ticks; after HUB_ACTION_MAX_FAILURES failures give the
        task up (logged) so a permanently failing action cannot spin forever.
        """
        if res.get("ok"):
            task.failures = 0
            return True
        task.failures += 1
        err = res.get("error") or res.get("message") or f"status {res.get('status_code', '?')}"
        print(f"[action] could not {what}: {err} (failure {task.failures}/{HUB_ACTION_MAX_FAILURES})", flush=True)
        self.decisions.record("action verification", f"retry {what}", f"API reported failure: {err}")
        if task.failures >= HUB_ACTION_MAX_FAILURES:
            self.say(f"I couldn't {what} after {task.failures} tries: {err}")
            return True
        return False

    # ------------------------------------------------ stack-aligned hand mining
    def _align_stack_task(self, task: Task, state: dict[str, Any], have: int) -> None:
        """Set task.amount to the shared stack target (100..200, or Sora's live overlay value)."""
        if not task.objective_amount:
            task.objective_amount = int(task.amount)
        if task.source == "command" and not task.stack_aligned and MIN_ORE_PER_NODE <= task.amount <= max_ore_for(task.item):
            target = int(task.amount)  # Sora asked for an explicit amount inside the stack range
        else:
            target = select_ore_target(task.item, task.objective_amount, live_override=self.live_collection_override)
        # Inventory limits are applied separately by cap_target_to_capacity / the full-inventory stop,
        # so a slot filled by the ore itself never lowers an in-progress 200 target to 100.
        if task.stack_aligned and target != task.amount:
            print(f"[mining] {task.item} target changed {task.amount} -> {target}"
                  + (" (live overlay)" if self.live_collection_override else ""), flush=True)
        if not task.stack_aligned:
            print(f"[mining] {task.item}: objective needs {task.objective_amount}, stack target {target} "
                  f"(have {have})", flush=True)
        task.amount = int(target)
        task.stack_aligned = True
        task.label = f"get {task.amount} {task.item} (objective {task.objective_amount})"

    def _finish_stack_task(self, task: Task, state: dict[str, Any], have: int, reason: str) -> bool:
        print(f"[mining] {task.item}: {reason} (have {have}, target {task.amount}, "
              f"objective {task.objective_amount})", flush=True)
        self._mining_target_id = None
        self._scanned_for_task = None
        if self.temporary_buildings and not self._has_queued_craft():
            if not self.recycle_temporary_buildings(state):
                return False
        if task.source == "command" and task.announce:
            self.say(f"Done: you have {have} {task.item}.")
        return True

    def _run_stack_mining_task(self, task: Task, state: dict[str, Any], inv: dict[str, int]) -> bool:
        """Hand-mine Iron Ore / Copper Ore / Limestone to the shared stack target.

        Stop conditions, checked before starting AND every tick while mining:
        - inventory total reached the stack target (100..200 or Sora's live overlay value)
        - the inventory cannot accept any more of this resource (full) -> stop, log, let the
          planner move on to crafting / depositing / building.
        """
        have = inv.get(task.item, 0)
        self._align_stack_task(task, state, have)  # re-evaluated every tick: overlay edits apply immediately
        target = task.amount
        capacity = remaining_ore_capacity(state, task.item)
        effective = cap_target_to_capacity(target, have, state, task.item)
        self.push_collection_status(task.item, have, effective, task.objective_amount)

        if have >= target:
            if state.get("is_mining"):
                # Hard stop at the stack target: release the E hold now instead of letting the
                # running chunk keep chiseling past the target.
                self._stop_chisel_session(task, "stack target reached while mining")
                self._input_key("E", "release")
            return self._finish_stack_task(task, state, have, "stack target reached")
        if capacity <= 0:
            self.full_inventory_resources.add(task.item)
            if state.get("is_mining"):
                return False  # let the running chisel session end on its own, then finish next tick
            return self._finish_stack_task(
                task, state, have,
                "inventory full for this resource (no free slot or partial-stack room); stopping mining "
                "and moving on to crafting/depositing/building")
        if have >= effective:
            self.full_inventory_resources.add(task.item)
            if state.get("is_mining"):
                return False
            return self._finish_stack_task(task, state, have, "remaining inventory capacity reached")
        if False:  # attempt-count give-up disabled for stack mining (see run_task)
            print(f"[mining] {task.item}: giving up after {task.attempts} attempts (have {have}/{effective})",
                  flush=True)
            return True
        return self._mine_raw_resource(task, state, effective - have, stop_at=effective)

    def _trace(self, phase: str) -> None:
        if not self.mining_trace or self.mining_trace[-1] != phase:
            self.mining_trace.append(phase)
        if len(self.mining_trace) > 200:
            del self.mining_trace[:100]

    def _memory_nodes(self) -> list[dict[str, Any]]:
        out = []
        for n in self.memory.discovered_nodes.values():
            out.append({"id": n.node_id, "resource": n.resource, "purity": n.purity,
                        "position": dict(n.position), "occupied": n.occupied})
        return out

    def _mine_raw_resource(self, task: Task, state: dict[str, Any], need: int,
                           stop_at: int | None = None) -> bool:
        """Mining flow: ping scanner -> scan reachable ore node -> walk into mining position -> chisel-mine.

        There is deliberately NO miner-building step (Sora: "Not miner placement. It needs to find a
        place to get the ore."). Nodes that report movement 'stuck' are remembered as unreachable and
        the next reachable node is chosen instead of stalling.
        """
        if state.get("is_mining"):
            self._trace("chisel_mine")
            if stop_at is not None and task.item in STACK_MINED_RESOURCES:
                # Live overlay may have lowered the target mid-session: stop once it is reached.
                if inventory_counts(state).get(task.item, 0) >= stop_at:
                    self._stop_chisel_session(task, "target reached during mining")
            return False  # wait for active physical mining session

        mv = state.get("movement") or {}
        # Handle each 'stuck' episode once: the status stays 'stuck' until the next move is issued,
        # so without this latch the NEXT node would be blamed for the previous node's stuck status.
        if mv.get("status") != "stuck":
            self._stuck_handled = False
        if mv.get("status") == "stuck" and self._mining_target_id and not getattr(self, "_stuck_handled", False):
            self._stuck_handled = True
            self.ore_access.mark_unreachable(self._mining_target_id, "movement stuck while walking to it")
            self.decisions.record("mining", "switch ore node",
                                  f"node {self._mining_target_id} unreachable (movement stuck); trying next reachable node")
            self._mining_target_id = None
            self._scanned_for_task = None

        # Step 1: real in-game Resource Scanner ping (visible pulse), once per node scan.
        if self._scanned_for_task != id(task) or self._mining_target_id is None:
            self.scanner_ping.ping(reason=f"scan for {task.item}")
            self._trace("ping_resource_scanner")
            # Step 2: scan and select a reachable, accessible node of the needed resource.
            choice = self.ore_access.select(state, task.item, extra_nodes=self._memory_nodes())
            self._trace("scan_reachable_ore_node")
            self.decisions.record("mining: scan_reachable_ore_node", f"mine {task.item}", choice.reason,
                                  node_id=(choice.node or {}).get("id"), rejected=choice.rejected)
            if not choice.node:
                self.say(f"I can't find a reachable {task.item} node.")
                self._mining_target_id = None
                return True
            self._mining_target_id = str(choice.node.get("id"))
            self._scanned_for_task = id(task)

        node = self._node_by_id(state, self._mining_target_id)
        if node is None:
            self._mining_target_id = None
            return False
        if self.ore_access.reject_reason(node, (state.get("pioneer") or {}).get("position")):
            self._mining_target_id = None
            return False
        if self.depleted.is_skipped(node.get("id"), self._game_time(state)):
            self._mining_target_id = None
            self._scanned_for_task = None
            return False

        # Step 3: walk into a mining position on the node (grounded, never teleport).
        if not self._approach(state, node):
            self._trace("walk_to_mining_position")
            return False
        # Step 4: real chisel-mining action, only once in position.
        pos = node.get("position")
        if pos:
            self.client.look(pos["x"], pos["y"], pos["z"])
        # The current C++ build clamps one request to 50; the session is simply continued until stop_at.
        if not self._ensure_mining_hand_ready(state):
            return False
        before = inventory_counts(state).get(task.item, 0)
        res = self.client.mine(node_id=node["id"], amount=max(1, min(int(need), MINE_REQUEST_CHUNK))
                               if stop_at is not None else need)
        self._trace("chisel_mine")
        if res.get("ok") and not (res.get("data") or {}).get("needs_move"):
            self._session_node = str(node["id"])
            self._session_item = task.item
            self._session_have = before
            self._session_open = True
            self._session_seen_mining = False
            self._believed_mining = True
            if self.self_improver is not None:
                self.self_improver.note_session_open(self._session_node, self._game_time(state))
        data = res.get("data") or {}
        if res.get("ok") and data.get("needs_move"):
            return False
        if not res.get("ok"):
            self.say(f"Couldn't mine {task.item}: {res.get('error', 'unknown error')}")
            return True
        return False

    def _stop_chisel_session(self, task: Task, reason: str) -> None:
        """Best effort: POST /api/physical/mine/stop if the C++ build offers it (404 ignored).

        Without that route the running session ends by itself at its own chunk target (<= 50) or
        duration, and the Python side does not start another session.
        """
        if getattr(self, "_mine_stop_missing", False) or getattr(self, "_mine_stop_sent", False):
            return
        self._mine_stop_sent = True
        try:
            resp = self.client._request("POST", "/api/physical/mine/stop", {})
        except Exception:
            return
        if isinstance(resp, dict) and resp.get("status_code") in (404, 405, 501):
            self._mine_stop_missing = True
        print(f"[mining] {task.item}: requested chisel stop ({reason})", flush=True)

    def _node_by_id(self, state: dict[str, Any], node_id: str | None) -> dict[str, Any] | None:
        for n in state.get("resource_nodes") or []:
            if str(n.get("id")) == str(node_id):
                return n
        for n in self._memory_nodes():
            if str(n.get("id")) == str(node_id):
                return n
        return None

    def _find_node(self, state: dict[str, Any], item: str) -> dict[str, Any] | None:
        nodes = [n for n in state.get("resource_nodes") or [] if item and item.lower() in str(n.get("resource", "")).lower()]
        if not nodes:
            return None
        return min(nodes, key=lambda n: float(n.get("distance", 0)))

    def _approach_position(self, state: dict[str, Any], pos: dict[str, float], reach_cm: float) -> bool:
        """Grounded walk toward a world position. Returns True once within reach_cm. Never teleports."""
        pioneer_pos = (state.get("pioneer") or {}).get("position")
        if pioneer_pos and distance(pioneer_pos, pos) <= reach_cm:
            return True
        mv = state.get("movement") or {}
        if self.wall_router.detour_active():
            return False  # a wall detour leg is in progress; don't re-issue the straight line
        if mv.get("status") == "moving" and mv.get("has_target"):
            tgt = mv.get("target")
            # Keep walking only if the active move already heads for this position; otherwise
            # (e.g. the previous node was given up after wall detours) re-route to the new one.
            if not tgt or distance(tgt, pos) <= max(300.0, reach_cm):
                return False
        waypoint = pos
        if pioneer_pos and self.defender is not None and self.memory.threat_zones:
            waypoint = self.defender.compute_safe_waypoint(pioneer_pos, pos)
        self.client.move(waypoint["x"], waypoint["y"], waypoint["z"], acceptance_radius=max(120.0, reach_cm - 60.0))
        return False

    def _approach(self, state: dict[str, Any], node: dict[str, Any], stay: bool = False) -> bool:
        """Grounded walk toward a resource node. Returns True once within physical mining range (<= 340cm)."""
        if float(node.get("distance", 1e9)) <= MINE_REACH_CM:
            return True
        return self._approach_position(state, node["position"], MINE_REACH_CM)


    # ------------------------------------------- wall/cliff bounce detour routing
    def _wall_goal(self, state: dict[str, Any]) -> tuple[dict[str, float] | None, str | None]:
        """Goal of the current walk: the mining target node if one is selected, else the move target."""
        if self._mining_target_id:
            node = self._node_by_id(state, self._mining_target_id)
            if node and node.get("position"):
                return node["position"], str(self._mining_target_id)
        mv = state.get("movement") or {}
        if mv.get("has_target") and mv.get("target"):
            return mv["target"], None
        return None, None

    def _wall_move(self, wp: dict[str, float], radius: float = 250.0) -> None:
        self.client.move(float(wp["x"]), float(wp["y"]), float(wp.get("z", 0.0)), acceptance_radius=radius)

    def _note_wall_stall(self, action: dict[str, Any], outcome: str) -> None:
        if self.self_improver is None:
            return
        try:
            self.self_improver.note_wall_stall(action.get("spot"), action.get("node_id"), outcome)
        except Exception as exc:  # learning must never break play
            print(f"[learn] wall-stall note failed: {exc!r}", flush=True)

    def _flush_wall_events(self) -> None:
        # Persist wall-stall / detour outcomes (blocked zones, side+radius that cleared, unreachable).
        events = self.wall_router.pop_events()
        if not events or self.self_improver is None:
            return
        try:
            self.self_improver.note_wall_events(events, self.wall_router.learned_snapshot())
        except Exception as exc:  # learning must never break play
            print(f"[learn] wall event save failed: {exc!r}", flush=True)

    def _handle_wall_detour(self, state: dict[str, Any]) -> bool:
        """Detect wall/cliff bounce stalls while move=moving and route around them.

        Returns True when this tick was consumed by a detour action.
        """
        if state.get("autopilot_paused"):
            return False
        gt = self._game_time(state)
        if self._wall_hold_until is not None:
            if gt < self._wall_hold_until:
                return True
            self._wall_hold_until = None
        goal, nid = self._wall_goal(state)
        try:
            action = self.wall_router.observe(state, goal, nid, time.monotonic())
        except Exception as exc:
            print(f"[wall] detector error: {exc!r}", flush=True)
            return False
        if action is None:
            # Proactive: steer around a remembered / learned wall spot ahead before bouncing into it.
            pos = (state.get("pioneer") or {}).get("position")
            if pos and goal and not state.get("is_mining") and not self.wall_router.detour_active():
                try:
                    action = self.wall_router.proactive_check(pos, goal, nid)
                except Exception as exc:
                    print(f"[wall] proactive check error: {exc!r}", flush=True)
                    action = None
            if action is None:
                self._flush_wall_events()
                return False
        kind = action["type"]
        if kind in ("detour", "forward", "resume"):
            self._wall_move(action["waypoint"], 250.0 if kind != "resume" else 200.0)
            wp = action["waypoint"]
            extra = ""
            if kind == "detour":
                sp = action["spot"]
                extra = (f" (attempt {action['attempt']}, {action['side']} {action['lateral_cm']:.0f}cm) "
                         f"stall at ({sp['x']:.0f}, {sp['y']:.0f}, {sp['z']:.0f})")
                if not action.get("proactive"):
                    self._note_wall_stall(action, f"detour {action['attempt']} {action['side']}")
            print(f"[wall] {kind}: {action['reason']}{extra} -> move to ({wp['x']:.0f}, {wp['y']:.0f}, {wp['z']:.0f})",
                  flush=True)
            self._flush_wall_events()
            return True
        self._flush_wall_events()
        if kind == "blocked_again":
            sp = action["spot"]
            print(f"[wall] {action['reason']} at ({sp['x']:.0f}, {sp['y']:.0f}); staying on the next reachable node",
                  flush=True)
            return False
        if kind == "give_up":
            node = action.get("node_id")
            sp = action["spot"]
            if node:
                self.ore_access.mark_unreachable(str(node), "wall/cliff bounce; lateral detours failed")
                self.decisions.record("mining", "switch ore node",
                                      f"node {node} unreachable ({action['reason']}); trying next reachable node")
            if self._mining_target_id and (node is None or str(self._mining_target_id) == str(node)):
                self._mining_target_id = None
                self._scanned_for_task = None
            self._note_wall_stall(action, "gave up node")
            print(f"[wall] give_up: node {node} {action['reason']} at ({sp['x']:.0f}, {sp['y']:.0f}); "
                  f"trying next reachable node", flush=True)
            # Hold still for a moment? No: let the task pick the next node on the next tick.
            return True
        return False

    # ------------------------------------------------------- Defender combat
    def _handle_combat(self, state: dict[str, Any]) -> bool:
        """Physical Defender combat. Returns True when combat consumed this tick."""
        if self.defender is None:
            return False
        if state.get("autopilot_paused"):
            # A deliberate pause (/ai pause, stop, player takeover) still stops combat. But the mod's
            # "Manual movement input detected" auto-pause is tripped by the Defender's own combat
            # keys: let combat run so it can resume at once (and keep fighting).
            reason = str(state.get("pause_reason") or "").lower()
            if "manual movement input" not in reason:
                return False
        try:
            res = self.defender.combat_tick(
                state, mining_hint=bool(self._believed_mining or self._session_open))
        except Exception as exc:  # combat must never crash the planner loop
            print(f"[combat] error: {exc!r}", flush=True)
            return False
        if res.started and res.interrupted_mining:
            # The E hold was released for combat: do not judge that stop as a depleted node.
            self._combat_interrupted_mining = True
        if res.finished:
            if res.encounter is not None:
                self._note_combat(res.encounter)
                if combat_was_kill(res.encounter):
                    self._remains_kill = res.encounter
            if self._combat_interrupted_mining:
                self._combat_interrupted_mining = False
                # Holster (H) already happened in combat end; make sure the hand is chisel-ready.
                self._session_open = False
                self._session_seen_mining = False
                self._believed_mining = False
                self._restart_chisel_hold(state)
            return True
        return bool(res.active)

    def _handle_remains_pickup(self, state: dict[str, Any]) -> bool:
        """Right after a kill, grab only the nearest enemy remains within 500 cm (walk if needed + E).

        Never paths farther than that; distant remains are skipped and the active task continues.
        Sora's override, a nearby hostile or poison gas cancels it. Returns True if this tick was used.
        """
        kill, self._remains_kill = self._remains_kill, None
        if kill is None and self._remains_target is None:
            return False
        why = remains_blocked_by(state)
        if why:
            if self._remains_target is not None or kill is not None:
                print(f"[remains] skipped: {why}", flush=True)
            self._remains_target = None
            return False
        if kill is not None:
            target, dist = nearest_close_remains(state, kill)
            if target is None:
                print(f"[remains] none within 500 cm after the kill (nearest {dist:.0f} cm); continuing the task",
                      flush=True)
                return False
            self._remains_target, self._remains_ticks = target, 0
            print(f"[remains] nearest enemy remains {dist:.0f} cm away; quick pickup", flush=True)
        target = self._remains_target
        pos = _xyz_of(state.get("pioneer") or {})
        self._remains_ticks += 1
        try:
            if pos is not None and math.dist(pos, target["pos"]) > REMAINS_REACH_CM and self._remains_ticks <= 6:
                self.client.move(*target["pos"], acceptance_radius=150.0)
                return True
            x, y, z = target["pos"]
            self.client.look(x, y, z)
            self._input_key("E", "tap")
            self.client.interact(str(target["id"]) if target.get("id") else None)
        except Exception as exc:  # pickup must never break the planner loop
            print(f"[remains] pickup failed: {exc!r}", flush=True)
        print("[remains] pickup attempt done (E + interact); resuming the task", flush=True)
        self._remains_target = None
        return True

    def _note_combat(self, encounter: dict[str, Any]) -> None:
        if self.self_improver is None:
            return
        try:
            self.self_improver.note_combat(encounter)
        except Exception as exc:  # learning must never break play
            print(f"[learn] combat note failed: {exc!r}", flush=True)

    def _handle_berry_cylinder(self, state: dict[str, Any]) -> bool:
        """Hard-coded top priority: a Paleberry inside the forward cylinder (ahead <= 1200 cm,
        sideways <= 375 cm) is picked now by real walking + E/interact, over mining/scouting/travel.

        Yields to Sora's override/pause/command, a hostile within 1500 cm or poison gas.
        Picked or empty bushes are remembered so it never loops on them. True if this tick was used.
        """
        lp = state.get("last_pickup")
        if isinstance(lp, dict) and is_foliage_pickup(lp) and _xyz_of(lp) is not None:
            self._berry_depleted.mark(_xyz_of(lp), reason="already picked")
        why = remains_blocked_by(state)  # Sora's pause / command, hostile within 1500 cm, poison gas
        if not why and state.get("autopilot_paused"):
            why = "autopilot paused (manual input)"
        if not why and (state.get("user_override") or state.get("manual_override")):
            why = "Sora's manual override"
        if not why and (self.active_command or any(t.source == "command" for t in self.tasks)):
            why = "Sora's command"
        if why:
            self._berry_target = None
            return False
        spot = select_forward_cylinder_berry(state, self._berry_depleted)
        if self._berry_target is not None and spot is None:
            self._berry_depleted.mark(self._berry_target, reason="picked / gone")
            self._berry_target = None
        if spot is None:
            return False
        key = (spot.x, spot.y, spot.z)
        if self._berry_target != key:
            self._berry_target, self._berry_ticks = key, 0
            print(f"[berry] {spot.item} {spot.distance:.0f} cm ahead in the forward cylinder; picking it now",
                  flush=True)
        self._berry_ticks += 1
        if self._berry_ticks > 12:  # unreachable / never picked: remember and move on
            self._berry_depleted.mark(key, reason="not picked after 12 ticks")
            self._berry_target = None
            return False
        try:
            if spot.distance > 300.0:  # interact reach is 350 cm in the mod
                self.client.move(spot.x, spot.y, spot.z, acceptance_radius=150.0)  # grounded walk
                return True
            self.client.look(spot.x, spot.y, spot.z)
            self._input_key("E", "tap")
            self.client.interact(str(spot.raw["id"]) if spot.raw.get("id") else None)
        except Exception as exc:  # berry pickup must never break the planner loop
            print(f"[berry] pickup failed: {exc!r}", flush=True)
        return True

    # ------------------------------------------------------------------- loop

    # ------------------------------------------------ mining recovery (deposits, pause/stall)
    def _game_time(self, state: dict[str, Any]) -> float:
        try:
            return float(state.get("game_time_seconds") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _observe_game_time(self, state: dict[str, Any]) -> bool:
        """Track game time. Returns True when this tick should be skipped (game paused/stalled)."""
        status = self.game_stall.observe(state.get("game_time_seconds"))
        if status == "stalled":
            if self._believed_mining or state.get("is_mining") or self._session_open:
                self._pause_interrupted_mining = True
            if self.game_stall.unchanged == self.game_stall.stall_ticks:
                print(f"[stall] game_time stuck at {self._game_time(state):.1f} for "
                      f"{self.game_stall.unchanged} ticks; game paused or stalled"
                      f"{' while mining' if self._pause_interrupted_mining else ''}", flush=True)
            return True
        if status == "resumed":
            print(f"[stall] game_time advancing again at {self._game_time(state):.1f}", flush=True)
            if self._pause_interrupted_mining:
                self._pause_interrupted_mining = False
                self._restart_chisel_hold(state)
                self.depleted.sync_scanner(self.ore_access, self._game_time(state))
                return False  # give the fresh chisel session a tick before judging it
        self._track_mining_session(state)
        return False

    def _input_key(self, key: str, action: str) -> None:
        try:
            self.client._request("POST", "/api/input/key", {"key": key, "action": action})
        except Exception as exc:  # best effort
            print(f"[mining] input key {key} {action} failed: {exc}", flush=True)

    # ------------------------------------------------ tool equip / chisel-ready hand check
    HAND_STATE_KEYS = ("equipped_equipment", "hand_equipment", "active_equipment", "equipped_item",
                       "hand_item", "held_item")
    WEAPON_WORDS = ("zapper", "rifle", "rebar", "nobelisk", "stun", "blade", "weapon", "sword", "boombox")

    def _hand_equipment(self, state: dict[str, Any]) -> str | None:
        """Equipped hand item if the C++ mod reports it in /api/state (None = not reported)."""
        pioneer = state.get("pioneer") if isinstance(state.get("pioneer"), dict) else {}
        for c in (pioneer, state):
            for k in self.HAND_STATE_KEYS:
                if k in c and c[k] is not None:
                    v = c[k]
                    if isinstance(v, dict):
                        v = v.get("item") or v.get("name") or v.get("class") or ""
                    if isinstance(v, list):
                        v = ", ".join(str(x.get("item", x) if isinstance(x, dict) else x) for x in v)
                    return str(v)
        for k in ("hands_holstered", "equipment_holstered", "holstered"):
            if state.get(k) is True or pioneer.get(k) is True:
                return ""
        return None

    def _ensure_mining_hand_ready(self, state: dict[str, Any]) -> bool:
        """Equip the Xeno-Zapper once, then holster it (H) so mining uses the built-in chisel.

        Returns True only when the hand is mining-ready (no weapon in hand). If /api/state reports
        the equipped hand item and it is a weapon, holster again and refuse to start the E hold.
        """
        hand = self._hand_equipment(state)
        if not self.tool_sequence_done:
            inv = inventory_counts(state)
            step = str(state.get("onboarding_step") or "")
            if inv.get("Xeno-Zapper", 0) > 0 or "XenoZapper" in step:
                self._input_key("1", "tap")  # hotbar slot 1 holds the starting Xeno-Zapper
                self.tool_sequence_log.append("equip_xeno_zapper")
                print("[equip] equipped Xeno-Zapper (hotbar 1) for onboarding " + step, flush=True)
            self._input_key("H", "tap")  # holster -> empty hands -> built-in chisel via E
            self.tool_sequence_log.append("holster_to_chisel")
            print("[equip] holstered (H): switching back to the chisel before mining", flush=True)
            self.tool_sequence_done = True
            self.mining_hand_ready = True
            # Sequence issued; fall through to the hand check below before the first E hold.
        if hand is not None and any(w in hand.lower() for w in self.WEAPON_WORDS):
            self._input_key("H", "tap")
            self.mining_hand_ready = False
            self.tool_sequence_log.append("holster_weapon_in_hand")
            print(f"[equip] weapon in hand ({hand}); holstered again, not mining yet", flush=True)
            return False
        if hand is not None:
            self.mining_hand_ready = True
        if not self.mining_hand_ready:
            return False
        return True

    def _restart_chunk_amount(self, state: dict[str, Any], item: str | None) -> int:
        """Clamp a post-pause chisel restart to what is still needed for the stack target."""
        task = self.tasks[0] if self.tasks else None
        if task is None or not item or item not in STACK_MINED_RESOURCES or task.item != item:
            return MINE_REQUEST_CHUNK
        have = inventory_counts(state).get(item, 0)
        target = int(task.amount) if task.stack_aligned else max_ore_for(item)
        target = cap_target_to_capacity(target, have, state, item)
        return max(1, min(MINE_REQUEST_CHUNK, target - have))

    def _restart_chisel_hold(self, state: dict[str, Any]) -> None:
        """After a pause/unpause the held E key is dropped: restart the chisel hold from scratch."""
        node_id = state.get("mining_node_id") or self._session_node or self._mining_target_id
        print(f"[mining] restarting E-key chisel hold from scratch after pause (node {node_id})", flush=True)
        self._input_key("E", "release")
        # Close any stale session on the node that was interrupted; not a depletion signal.
        self._session_open = False
        self._session_seen_mining = False
        self._believed_mining = False
        gt = self._game_time(state)
        if node_id and self.depleted.is_skipped(node_id, gt):
            node_id = None
        if node_id:
            self._mining_target_id = str(node_id)
        else:
            self._mining_target_id = None
            self._scanned_for_task = None
        if node_id:
            task = self.tasks[0] if self.tasks else None
            item = task.item if task is not None else None
            if not self._ensure_mining_hand_ready(state):
                return
            self._session_have = inventory_counts(state).get(item, 0) if item else 0
            res = self.client.mine(node_id=str(node_id), amount=self._restart_chunk_amount(state, item))
            self._session_node = str(node_id)
            self._session_item = item
            self._session_open = True
            self._believed_mining = True
            if not res.get("ok"):
                print(f"[mining] chisel restart request failed: {res.get('error')}", flush=True)

    def _track_mining_session(self, state: dict[str, Any]) -> None:
        if self._combat_interrupted_mining or (self.defender is not None and self.defender.in_combat):
            return  # combat released E on purpose; not a finished/depleted mining session
        gt = self._game_time(state)
        mining = bool(state.get("is_mining"))
        if mining:
            nid = state.get("mining_node_id") or self._mining_target_id
            if not self._session_open or (nid and self._session_node and str(nid) != self._session_node):
                self._open_session(state, nid)
            self._session_seen_mining = True
            self._believed_mining = True
            return
        if self.game_stall.frozen:
            return  # game time not advancing: never judge a session while paused
        if self._session_open and self._session_seen_mining:
            self._close_session(state, gt)
        elif self._session_open and not self._session_seen_mining:
            # Requested but never observed mining: a session that ended before the next poll
            # (e.g. depleted deposit stopping in 0.0 s), unless the request was a needs_move.
            self._close_session(state, gt)
        self.depleted.sync_scanner(self.ore_access, gt)

    def _open_session(self, state: dict[str, Any], node_id: str | None) -> None:
        task = self.tasks[0] if self.tasks else None
        item = (task.item if task is not None else None) or self._session_item
        self._session_node = str(node_id) if node_id else self._mining_target_id
        if self.self_improver is not None:
            self.self_improver.note_session_open(self._session_node, self._game_time(state))
        self._session_item = item
        self._session_have = inventory_counts(state).get(item, 0) if item else 0
        self._session_open = True
        self._session_seen_mining = False

    def _close_session(self, state: dict[str, Any], gt: float) -> None:
        item = self._session_item
        have = inventory_counts(state).get(item, 0) if item else 0
        gained = have - self._session_have
        node_id = self._session_node
        self._session_open = False
        self._session_seen_mining = False
        self._believed_mining = False
        verdict = self.depleted.note_session_end(node_id, gained, gt)
        if self.self_improver is not None:
            self.self_improver.note_node_session(node_id, item, gained, gt, verdict)
        if verdict:
            print(f"[mining] node {node_id} {verdict} (gained {gained}); skipping it and choosing the next "
                  f"reachable node", flush=True)
            if str(self._mining_target_id) == str(node_id):
                self._mining_target_id = None
                self._scanned_for_task = None
        self.depleted.sync_scanner(self.ore_access, gt)

    def _manual_pause_auto_resume(self, state: dict[str, Any]) -> bool:
        """Paused by 'Manual movement input detected': resume once the pioneer has not moved or turned
        for manual_resume_idle_s (the mod reports no key state while paused, so a pose change is the
        sign of new manual input). shortcut: knockback/falling also counts as movement, fine since it
        only delays handback. True if autopilot was resumed."""
        if not state.get("autopilot_paused") or "manual movement input" not in str(
                state.get("pause_reason") or "").lower():
            self._manual_idle_since = self._manual_pose = None
            return False
        p = state.get("pioneer") or {}
        if not p.get("present", True):
            return False
        pose = tuple(float((p.get(k) or {}).get(a, 0.0)) for k, axes in
                     (("position", "xyz"), ("rotation", ("pitch", "yaw", "roll"))) for a in axes)
        now = time.monotonic()
        prev = self._manual_pose
        moved = prev is None or math.dist(pose[:3], prev[:3]) > 5.0 or any(
            abs((a - b + 180.0) % 360.0 - 180.0) > 1.0 for a, b in zip(pose[3:], prev[3:]))
        if moved or self._manual_idle_since is None:
            self._manual_idle_since, self._manual_pose = now, pose
            return False
        if now - self._manual_idle_since < self.manual_resume_idle_s:
            return False
        try:
            self.client.autopilot_pause_settings(paused=False)
        except Exception as exc:
            print(f"[autopilot] auto-resume after manual override failed: {exc!r}", flush=True)
            return False
        print(f"[autopilot] no manual input for {self.manual_resume_idle_s:.0f}s after Sora's override; "
              f"autopilot resumed", flush=True)
        self._manual_idle_since = self._manual_pose = None
        return True

    def step(self) -> dict[str, Any]:
        state = self.client.get_state()
        if not state.get("ok", True) and "pioneer" not in state:
            return state
        if _pioneer_is_dead(state):  # Let the player decide how to recover.
            return state
        if self.self_improver is not None:
            t = self.tasks[0] if self.tasks else None
            label = (t.label or f"{t.kind} {t.item}".strip()) if t is not None else None
            self.self_improver.observe_tick(state, label)
        if self._observe_game_time(state):
            return state
        if self._manual_pause_auto_resume(state):
            state = self.client.get_state()
        # Defender combat runs before wall detours / health / tasks so an attack interrupts them.
        if self._handle_combat(state):
            return state
        if self._handle_remains_pickup(state):
            return state
        if self._handle_berry_cylinder(state):
            return state
        if self._handle_wall_detour(state):
            return state
        self.sync_collection_target(state)

        if self.scout is not None:
            self.scout.observe(state)

        for cmd in state.get("commands") or []:
            text = str(cmd.get("text", "")).strip()
            if text:
                self.command_queue.append(text)

        if self.command_queue:
            self.tasks = deque(t for t in self.tasks if t.source == "command")
            while self.command_queue:
                self.handle_command(self.command_queue.popleft())
            state = self.client.get_state()
            for cmd in state.get("commands") or []:
                if cmd.get("text"):
                    self.command_queue.append(str(cmd["text"]))

        if state.get("autopilot_paused"):
            if "stop" in str(state.get("pause_reason", "")).lower() and self.tasks:
                self.tasks.clear()
                self.active_command = None
            return state

        # Top-of-stack orchestrator: HealthAgent curates details and issues the first directive each tick
        if self.health is not None:
            directive = self.health.issue_directive(state)
            self.last_directive = directive
            if directive.mode in ("heal", "retreat"):
                return state

        # (Legacy defender.evaluate used interact() and threat memory; real physical combat now runs
        # earlier in the tick via _handle_combat / DefenderAgent.combat_tick.)

        if not self.tasks:
            if self.temporary_buildings:
                self.recycle_temporary_buildings(state)
                return state
            if self.active_command:
                self.say(f"Finished: {self.active_command}.")
                self.active_command = None
                if self.return_to_menu_on_done and not self.session_completed:
                    self._finish_session_to_main_menu()
                return state
            self.plan_autonomous(state)
            if not self.tasks:
                if self.return_to_menu_on_done and not self.session_completed:
                    self._finish_session_to_main_menu()
                return state

        task = self.tasks[0]
        done = self.run_task(task, state)
        if done:
            self.tasks.popleft()
        return state


    def finalize_self_improvement(self, reason: str = "shutdown") -> dict[str, Any] | None:
        """Run the self-improvement pass and persist what this run learned (idempotent)."""
        if self.self_improver is None:
            return None
        return self.self_improver.finalize(reason)

    def _finish_session_to_main_menu(self) -> None:
        """Pause autopilot and return to Satisfactory's Main Menu screen without exiting the game."""
        self.session_completed = True
        try:
            self.client.autopilot("pause")
        except Exception:
            pass
        if self.on_session_complete is not None:
            self.on_session_complete()

    def _handle_factory_command(self, raw: str) -> None:
        from agent.build_executor import FactoryBuildExecutor
        from agent.factory_planner import RecipeCatalog, plan_factory
        from agent.layout_engine import design_facility

        parts = raw.split()
        verb = parts[0].lower()
        rest = parts[1:]
        rate: float | None = None
        if rest:
            try:
                rate = float(rest[-1])
                rest = rest[:-1]
            except ValueError:
                pass
        target = " ".join(rest).strip()
        if not target:
            self.say(f"Usage: /ai {verb} <item> [rate_per_min]")
            return

        recipes_resp = self.client.get_recipes()
        cat = RecipeCatalog.from_api(recipes_resp.get("data") or {}) if recipes_resp.get("ok") else RecipeCatalog()
        try:
            plan = plan_factory(target, rate, catalog=cat)
        except ValueError as exc:
            self.say(f"Could not plan factory: {exc}")
            return

        nodes_resp = self.client.get_world_nodes(unoccupied_only=True)
        nodes = (nodes_resp.get("data") or {}).get("nodes", []) if nodes_resp.get("ok") else []
        layout_resp = self.client.get_factory_layout()
        existing = (layout_resp.get("data") or {}).get("buildables", []) if layout_resp.get("ok") else []
        bp = design_facility(plan, world_nodes=nodes, existing_buildables=existing)

        if verb == "plan-factory":
            self.say(
                f"Plan for {plan.target_item} ({plan.target_rate_per_min:.0f}/min): "
                f"{len(plan.stages)} stages, {plan.total_power_mw:.0f} MW, "
                f"Mk.{plan.belt_tier} belts, {len(bp.buildings)} buildables."
            )
            return

        executor = FactoryBuildExecutor(self.client, announce_in_chat=True)
        res = executor.execute(bp)
        if res.status == "missing_materials":
            self.say(f"Cannot build {plan.target_item} yet - missing materials: {res.missing_materials}")
        elif res.status == "paused":
            self.say(f"Paused {plan.target_item} factory build ({len(res.placed_ids)} placed so far).")
        elif res.status == "completed":
            self.say(f"Built {plan.target_item} factory ({len(res.placed_ids)} buildables, {len(bp.conveyors)} belts, {len(bp.wires)} wires)!")
        else:
            self.say(f"Factory build finished with issues ({res.status}): {res.errors[:2]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pioneer Autopilot agent")
    parser.add_argument("--url", default="http://127.0.0.1:8090")
    parser.add_argument("--interval", type=float, default=1.5, help="seconds between steps")
    parser.add_argument("--steps", type=int, default=0, help="stop after N steps (0 = forever)")
    parser.add_argument("--command", action="append", default=[], help="queue a command as if typed in chat")
    parser.add_argument("--provider", default=None, help="xai | openai | anthropic | ollama | none")
    args = parser.parse_args(argv)

    llm = build_llm(args.provider)
    print(f"Pioneer Autopilot agent -> {args.url} (LLM: {llm.name if llm else 'none, deterministic planner'})")
    with PioneerClient(args.url) as client:
        planner = Planner(client=client, llm=llm)
        if planner.self_improve_startup:
            print(planner.self_improve_startup, flush=True)
        atexit.register(planner.finalize_self_improvement, "exit")

        def _on_signal(signum, _frame):  # let finally save lessons on Stop-Process-style termination
            raise SystemExit(128 + int(signum))

        for _sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGBREAK", None)):
            if _sig is not None:
                try:
                    signal.signal(_sig, _on_signal)
                except (ValueError, OSError):
                    pass
        for c in args.command:
            planner.command_queue.append(c)
        n = 0
        try:
          while args.steps == 0 or n < args.steps:
              try:
                  st = planner.step()
              except ModApiError as exc:
                  print(f"waiting for game: {exc}", file=sys.stderr, flush=True)
                  st = None
              if st is not None and (n % 5 == 0 or planner.tasks):
                  pos = (st.get("pioneer") or {}).get("position") or {}
                  task = planner.tasks[0].label or planner.tasks[0].kind if planner.tasks else "none"
                  mv = (st.get("movement") or {}).get("status", "?")
                  directive = planner.last_directive.mode if planner.last_directive else "-"
                  print(
                      f"[tick {n}] t={float(st.get('game_time_seconds', 0)):.1f} "
                      f"pos=({float(pos.get('x', 0)):.0f},{float(pos.get('y', 0)):.0f},{float(pos.get('z', 0)):.0f}) "
                      f"move={mv} mining={bool(st.get('is_mining'))} pickup={st.get('last_pickup')} "
                      f"paused={bool(st.get('autopilot_paused'))} health={directive} task={task}",
                      flush=True,
                  )
              n += 1
              time.sleep(args.interval)
        except KeyboardInterrupt:
            print("[learn] interrupted; saving what this run learned", flush=True)
        finally:
            planner.finalize_self_improvement("shutdown")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
