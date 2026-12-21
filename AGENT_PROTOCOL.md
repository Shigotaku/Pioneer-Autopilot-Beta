# Pioneer Autopilot: agent protocol

This is how **any** external agent (for example a voice or chat assistant) can control the Satisfactory pioneer.
Every agent uses the same local interface on the PC running the game, and nothing leaves the PC.

There are two equivalent ways in:

1. **CLI** (easiest from a local shell): `python -m agent.cli <command>`. It always prints **one JSON object**.
2. **HTTP JSON API** served by the C++ mod inside the game: `http://127.0.0.1:8090` (loopback only).

Working directory for the CLI: the repository root
Python: `.\.venv\Scripts\python.exe`

```powershell
cd Pioneer-Autopilot-Beta
.\.venv\Scripts\python.exe -m agent.cli status
```

> The public snapshot has no verified installable build. Use the mock server
> for offline testing: `python -m agent.mock_server --port 8090`.

## CLI commands

| Command | What it does | HTTP call |
| --- | --- | --- |
| `status` | Is the mod up, is a world/pioneer loaded, is the autopilot paused | `GET /api/health` |
| `cmd "<text>"` | Queue a goal as if Sora typed `/ai <text>` in chat, e.g. `cmd "mine 20 iron"` | `POST /api/command` |
| `pause` | Pause the autopilot now (it stops acting; Sora keeps control) | `POST /api/autopilot {"action":"pause"}` |
| `resume` | Resume the autopilot | `POST /api/autopilot {"action":"resume"}` |
| `stop` | Cancel current movement and pause | `POST /api/autopilot {"action":"stop"}` |
| `state` | Full world snapshot. **Consumes** unread `/ai` commands (see below) | `GET /api/state` |
| `state --peek` | Same snapshot, but leaves unread `/ai` commands queued for the planner | `GET /api/state?peek=1` |
| `help` | List commands as JSON (no network call) | none |

Global options (put them **before** the command):

| Option | Default | Meaning |
| --- | --- | --- |
| `--url URL` | `http://127.0.0.1:8090` (env `PIONEER_API_URL`) | Mod API base URL |
| `--timeout SECONDS` | `10` | HTTP timeout |
| `--sender NAME` | `agent-cli` (env `PIONEER_AGENT_NAME`) | Name recorded on queued commands, so the log shows which agent asked |
| `--compact` | off | Print the JSON on one line |

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | The mod answered with an error (`ok: false` or HTTP >= 400) |
| 2 | Bad usage (unknown or missing command); stdout is still JSON |
| 3 | The API is not reachable: game not running, mod not loaded, or wrong port |

### Output shape

Success:

```json
{
  "command": "pause",
  "url": "http://127.0.0.1:8090",
  "ok": true,
  "http_status": 200,
  "response": {"ok": true, "data": {"autopilot_paused": true, "movement": "idle"}}
}
```

`response` is the mod's own JSON, unchanged. `cmd` adds `"queued": "<text>"`, and `state` adds `"peek": true|false`.

Not reachable:

```json
{"command": "status", "url": "http://127.0.0.1:8090", "ok": false, "reachable": false,
 "error": "Pioneer Autopilot API not reachable at http://127.0.0.1:8090: ConnectError: ..."}
```

## HTTP API (for agents that prefer direct HTTP)

All responses are JSON objects with `"ok": true|false`. Errors carry `"error": "..."`.

| Method | Path | Body | Purpose |
| --- | --- | --- | --- |
| GET | `/api/health` | | `{"ok":true,"data":{"mod":"PioneerAutopilot","version":"0.1.0","world_loaded":bool,"autopilot_paused":bool}}` |
| GET | `/api/state` | | Full snapshot (below). Drains unread `/ai` commands |
| GET | `/api/state?peek=1` | | Full snapshot without draining unread `/ai` commands |
| POST | `/api/command` | `{"command":"mine 20 iron","sender":"grocky"}` | Queue a command as if typed in chat |
| POST | `/api/autopilot` | `{"action":"pause"\|"resume"\|"stop"\|"cancel"\|"toggle"\|"status"}` or `{"paused":true}` | Direct autopilot control. `cancel` stops movement without pausing |
| POST | `/api/chat` | `{"message":"...","sender":"Autopilot"}` | Post a line to the in-game chat |
| POST | `/api/action/move` | `{"x":..,"y":..,"z":..,"allow_teleport_fallback":false}` | Walk the pioneer to a position (cm) |
| POST | `/api/action/mine` | `{"resource":"Iron Ore"}` or `{"node_id":"..."}`, `"amount":5` | Mine a node in reach. Returns `needs_move` if too far |
| POST | `/api/action/craft` | `{"recipe":"Recipe_IronPlate_C","count":5}` | Hand-craft |
| POST | `/api/action/build` | `{"recipe":"Constructor","x":..,"y":..,"z":..,"yaw":0}` | Place a building |
| POST | `/api/action/dismantle` | `{"building_id":"..."}` or `{"type":"Constructor"}` | Dismantle |
| POST | `/api/action/milestone` | `{"action":"select","name":"..."}`, `{"action":"pay"}`, `{"action":"launch"}` | HUB milestone |

All `/api/action/*` calls return **409** while the autopilot is paused.

### `GET /api/state` snapshot

```
ok, game_time_seconds, autopilot_paused, pause_reason,
movement {status, has_target, target?},
pioneer {present, position{x,y,z}, rotation{pitch,yaw,roll}, health, max_health, inventory[{item,class,amount}]},
resource_nodes [{id,resource,resource_class,purity,position,distance,occupied}],
buildings [{id,type,position,yaw,distance}],
hub {active_milestone, remaining_cost, paid_off, available_milestones[{name,class,tier,cost}]},
space_elevator {phase_index, remaining_cost},
mam {ongoing, completed, research_tree_count},
available_recipes [...],
commands [{id,sender,text}]      <- unread /ai commands
```

## Rules for agents

1. **Sora's words win.** `pause` and `stop` take effect immediately, even if the planner is busy. Use them for
   "stop", "wait", "pause", or whenever Sora wants control back.
2. **Give goals with `cmd`**, for example `cmd "mine 20 iron"` or `cmd "craft 5 iron plates"`. The Python planner
   (`python -m agent.planner`) picks queued commands up and carries them out. `pause`, `resume` and `stop` sent
   through `cmd` are also understood by the planner.
3. **Reading state:** use `state --peek` unless you are the planner. A plain `state` removes the unread `/ai`
   commands from the queue, so the planner would never see them. The planner is the only consumer of that queue.
4. **Check `status` first.** If the exit code is 3, the game or the mod is not running. Tell Sora instead of retrying in a loop.
5. **Several agents may call at once.** Calls are independent HTTP requests handled on the game thread one at a time.
   Identify yourself with `--sender <agent name>`.
6. The API listens on loopback only and has no authentication. Do not expose port 8090 to the network.

## Voice examples

| Sora says | Agent runs |
| --- | --- |
| "How's the autopilot doing?" | `python -m agent.cli status` |
| "Mine twenty iron" | `python -m agent.cli cmd "mine 20 iron"` |
| "Pause" / "Wait" | `python -m agent.cli pause` |
| "Keep going" | `python -m agent.cli resume` |
| "Stop everything" | `python -m agent.cli stop` |
| "What's in my inventory?" | `python -m agent.cli state --peek` then read `response.pioneer.inventory` |


## v2 Autonomous Factory Designer & Builder

### CLI commands

| Command | What it does |
| --- | --- |
| `plan-factory <item> [--rate N] [--offline]` | Solves exact production ratios, belt tiers, power draw, material costs, and designs a collision-free 3D facility blueprint on the 8m (800cm) foundation grid. |
| `build-factory <item> [--rate N]` | Plans, validates, and autonomously builds the entire facility step-by-step via `/api/build/*`, respecting pause/manual takeover and verifying power & recipes. |

In-game chat commands:
- `/ai plan-factory <item> [rate]` — computes and announces a factory plan in chat.
- `/ai build-factory <item> [rate]` — designs and builds the facility autonomously.

### v2 HTTP Endpoints (`http://127.0.0.1:8090`)

| Method & Path | Purpose |
| --- | --- |
| `GET /api/recipes` | Unlocked production recipes (inputs, outputs, duration, produced_in) and buildable recipes (costs, power) plus `no_cost_mode`. |
| `GET /api/world/nodes` | Resource nodes (`?radius=50000&resource=Iron&unoccupied_only=1`) with purity, occupied status, and coordinates. |
| `GET /api/factory/layout` | Existing buildables in range with transforms, bounds, active recipe, power status, and factory/power connection points. |
| `POST /api/build/place` | Place a buildable by recipe at `x, y, z, yaw` (supports `snap_to_grid`, `exact_z`, `resource_node_id`). |
| `POST /api/build/recipe` | Set active recipe on a placed manufacturer (`building_id`, `recipe`). |
| `POST /api/build/conveyor` | Connect two buildables with a conveyor belt (`from_building_id`, `to_building_id`, optional `recipe`). |
| `POST /api/build/wire` | Connect two buildables with a power wire (`from_building_id`, `to_building_id`). |

## Physical Human-Like Action API (v2.1)

All movement and world interactions run as real in-world pioneer actions from the local camera (no teleporting, no direct inventory injection, no cross-map cheating):

- POST /api/action/move — Grounded walking with forward/left/right line-trace obstacle avoidance, low-obstacle jumping, cliff safety, and opportunistic in-path foliage/berry pickup (<= 280cm along current path, zero detours; toggleable via POST /api/autopilot {"opportunistic_pickup": true|false}).
- POST /api/physical/look — Smoothly interpolate camera toward (x, y, z) or target_id.
- POST /api/physical/mine — Requires <= 350cm to AFGResourceNode / AFGResourceDeposit; aims camera and runs real in-world mining (IFGUseableInterface::Execute_OnUse + ExtractResourceAndGiveToPlayer).
- POST /api/physical/interact — Requires <= 350cm to IFGUseableInterface actor (AFGItemPickup via PickUpItem or Execute_OnUse).
- POST /api/physical/craft — Requires <= 400cm to a placed UFGWorkBench component (Craft Bench / HUB Craft Bench / Workshop).
- POST /api/physical/hub — Requires a placed HUB (AFGBuildableTradingPost) within <= 500cm before select, pay, or launch.
- POST /api/physical/build, /api/physical/dismantle, /api/physical/conveyor, /api/physical/wire — Requires <= 2500cm Build Gun reach; aims camera, equips AFGBuildGun, activates UFGBuildGunStateBuild / UFGBuildGunStateDismantle so the real hologram is visible on screen, and deducts/refunds real inventory.

## Multi-Agent Hierarchy & Consensus Gate

- HealthAgent (agent/health.py) — Top-of-stack orchestrator: monitors pioneer HP and consumables (Paleberry, Beryl Nut, Bacon Agaric, Medicinal Inhaler), curates high-signal details for lower agents, and issues the first top-level directive (proceed | heal | retreat) each tick.
- Builder (Planner), ScoutAgent (agent/scout.py), and DefenderAgent (agent/defender.py) — Sit below HealthAgent, sharing lean SharedMemory (agent/shared_memory.py: explored sectors, discovered nodes, threat zones, unified live tech tree) and a 3-way consensus-gated ChatPort (agent/chat_port.py: all three lower agents must approve() a proposal before a single agreed message is emitted).
- Smart Build Gun Recycling — When crafting away from a Craft Bench, Builder places a temporary Craft Bench via Build Gun, crafts, and dismantles it with the Build Gun when done so 100% of materials return to inventory.
- Session Completion — Optional return_to_menu_on_done hook pauses autopilot and returns to Satisfactory's Main Menu screen without closing the game.
