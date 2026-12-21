"""Typed HTTP client for the Pioneer Autopilot mod API (http://127.0.0.1:8090).

All action methods target the physical human-like endpoints (/api/physical/*) so the
pioneer walks on the ground, aims the camera, mines/crafts/interacts in-world, and
builds/dismantles with the real Build Gun hologram.
"""

from __future__ import annotations

import sys
from typing import Any
from urllib.parse import urlsplit

import httpx

# Hard cheat lock: cheat/console/transfer endpoints, console-opener keys and cheat slash commands raise.
_CHEAT_PATHS = frozenset({
    "/api/console", "/api/cheat", "/api/give", "/api/teleport", "/api/unlock",
    "/api/transfer", "/api/buddy/give", "/api/buddy/transfer", "/api/inventory/transfer", "/api/inventory/add",
})
_CONSOLE_KEYS = frozenset({"~", "`", "tilde", "backquote", "grave", "oem_3", "vk_oem_3"})
_CHEAT_COMMANDS = ("/cheat", "/give", "/additem", "/fly", "/god", "/nocost", "/nopower",
                   "/teleport", "/tp", "/unlock", "/console", "/exec")
# On 8093 these routes act on the MAIN pioneer's inventory/keys in the mod, so the buddy may not use them.
_BUDDY_HOST_ROUTES = frozenset({
    "/api/physical/interact", "/api/physical/craft", "/api/action/craft", "/api/physical/build", "/api/action/build",
    "/api/build/place", "/api/build/recipe", "/api/physical/dismantle", "/api/action/dismantle",
    "/api/physical/conveyor", "/api/build/conveyor", "/api/physical/wire", "/api/build/wire",
    "/api/physical/hub", "/api/action/milestone",
})


def _cheat_attempt(path: str, json: dict[str, Any] | None, buddy: bool) -> str | None:
    route = urlsplit(path).path.rstrip("/").lower()
    body = json or {}
    if route in _CHEAT_PATHS:
        return f"endpoint {route}"
    if route == "/api/input/key" and str(body.get("key", "")).strip().lower() in _CONSOLE_KEYS:
        return f"console-opener key {body.get('key')!r}"
    if route in ("/api/chat", "/api/command"):
        for field in ("message", "command", "text"):
            words = str(body.get(field, "")).strip().lower().split()
            if words and words[0] == "/ai":
                words = words[1:]
            if words and words[0] in _CHEAT_COMMANDS:
                return f"cheat command {words[0]!r} on {route}"
    if buddy and route in _BUDDY_HOST_ROUTES:
        return f"cross-agent write: buddy port calling host-pioneer route {route}"
    return None


class ModApiError(RuntimeError):
    """Raised when the mod API cannot be reached."""


class PioneerClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8090", timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout)
        self._buddy = self.base_url.endswith(":8093")
        self._buddy_aim: dict[str, Any] = {}

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "PioneerClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if reason := _cheat_attempt(path, json, self._buddy):
            print(f"[CHEAT BLOCKED] CHEAT_ACCESS_DISABLED: {reason}", file=sys.stderr, flush=True)
            raise PermissionError(f"CHEAT_ACCESS_DISABLED: {reason}")
        if self._buddy and path == "/api/input/key":
            # The mod sends every key to the host player, even on the buddy port: only attack, via the buddy's own command.
            if (json or {}).get("key") != "LeftMouseButton" or (json or {}).get("action", "tap") != "tap":
                return {"ok": False, "error": "key not sent: the buddy has no keyboard", "status_code": 409}
            path, json = "/api/buddy/attack", dict(self._buddy_aim)
        try:
            resp = self._http.request(method, path, json=json, params=params)
        except httpx.HTTPError as exc:
            raise ModApiError(f"{method} {path} failed: {exc}") from exc
        try:
            data = resp.json()
        except ValueError:
            data = {"ok": False, "error": resp.text}
        if not isinstance(data, dict):
            data = {"ok": False, "error": "unexpected response"}
        data.setdefault("status_code", resp.status_code)
        return data

    # Read-only endpoints
    def health(self) -> dict[str, Any]:
        return self._request("GET", "/api/health")

    def get_state(self, peek: bool = False) -> dict[str, Any]:
        params = {"peek": "1"} if peek else None
        return self._request("GET", "/api/state", params=params)

    # Control & chat
    def chat(self, message: str, sender: str = "Autopilot") -> dict[str, Any]:
        return self._request("POST", "/api/chat", {"message": message, "sender": sender})

    def send_command(self, command: str, sender: str = "CLI") -> dict[str, Any]:
        return self._request("POST", "/api/command", {"command": command, "sender": sender})

    def autopilot(
        self,
        action: str = "status",
        *,
        opportunistic_pickup: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"action": action}
        if opportunistic_pickup is not None:
            body["opportunistic_pickup"] = bool(opportunistic_pickup)
        return self._request("POST", "/api/autopilot", body)

    # Grounded movement & camera look (no teleporting)
    def move(
        self,
        x: float,
        y: float,
        z: float,
        *,
        acceptance_radius: float = 200.0,
    ) -> dict[str, Any]:
        return self._request("POST", "/api/action/move", {
            "x": x,
            "y": y,
            "z": z,
            "acceptance_radius": acceptance_radius,
        })

    def look(
        self,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        *,
        target_id: str | None = None,
        duration: float = 1.5,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"duration": duration}
        if x is not None and y is not None and z is not None:
            body.update({"x": x, "y": y, "z": z})
        if target_id:
            body["target_id"] = target_id
        self._buddy_aim = {k: v for k, v in body.items() if k != "duration"}
        return self._request("POST", "/api/physical/look", body)

    # Real in-world physical actions
    def mine(
        self,
        resource: str | None = None,
        node_id: str | None = None,
        amount: int = 1,
        duration: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"amount": amount}
        if resource:
            body["resource"] = resource
        if node_id:
            body["node_id"] = node_id
        if duration is not None:
            body["duration"] = duration
        return self._request("POST", "/api/physical/mine", body)

    # Live editable collection-target overlay (C++ mod UI). The current C++ build may not
    # expose these routes yet; callers treat 404 / errors as "overlay not available".
    def get_collection_target(self) -> dict[str, Any]:
        return self._request("GET", "/api/collection_target")

    def post_collection_target(
        self,
        resource: str,
        collected: int,
        target: int,
        *,
        objective_need: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "resource": resource,
            "collected": int(collected),
            "target": int(target),
            "source": "agent",
        }
        if objective_need is not None:
            body["objective_need"] = int(objective_need)
        return self._request("POST", "/api/collection_target", body)

    def interact(self, target_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if target_id:
            body["target_id"] = target_id
        return self._request("POST", "/api/physical/interact", body)

    def craft(self, recipe: str, count: int = 1) -> dict[str, Any]:
        return self._request("POST", "/api/physical/craft", {"recipe": recipe, "count": count})

    def build(
        self,
        recipe: str,
        position: dict[str, float] | None = None,
        yaw: float = 0.0,
        *,
        preview_only: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"recipe": recipe, "yaw": yaw, "preview_only": preview_only}
        if position:
            body.update(position)
        return self._request("POST", "/api/physical/build", body)

    def dismantle(self, building_id: str | None = None, building_type: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if building_id:
            body["building_id"] = building_id
        if building_type:
            body["type"] = building_type
        return self._request("POST", "/api/physical/dismantle", body)

    def milestone(self, action: str, name: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"action": action}
        if name:
            body["name"] = name
        return self._request("POST", "/api/physical/hub", body)

    # Alias for clarity
    hub = milestone

    # Factory inspection endpoints
    def get_recipes(self) -> dict[str, Any]:
        return self._request("GET", "/api/recipes")

    def get_world_nodes(
        self,
        *,
        radius: float = 50000.0,
        resource: str | None = None,
        unoccupied_only: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"radius": radius}
        if resource:
            params["resource"] = resource
        if unoccupied_only:
            params["unoccupied_only"] = "1"
        return self._request("GET", "/api/world/nodes", params=params)

    def get_factory_layout(
        self,
        *,
        radius: float = 30000.0,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"radius": radius}
        if x is not None:
            params["x"] = x
        if y is not None:
            params["y"] = y
        if z is not None:
            params["z"] = z
        return self._request("GET", "/api/factory/layout", params=params)

    # Physical Build Gun factory construction endpoints
    def build_place(
        self,
        recipe: str,
        x: float,
        y: float,
        z: float,
        *,
        yaw: float = 0.0,
        snap_to_grid: bool = False,
        exact_z: bool = False,
        resource_node_id: str | None = None,
        preview_only: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "recipe": recipe,
            "x": x,
            "y": y,
            "z": z,
            "yaw": yaw,
            "snap_to_grid": snap_to_grid,
            "exact_z": exact_z,
            "preview_only": preview_only,
        }
        if resource_node_id:
            body["resource_node_id"] = resource_node_id
        return self._request("POST", "/api/physical/build", body)

    def build_recipe(self, building_id: str, recipe: str) -> dict[str, Any]:
        return self._request("POST", "/api/build/recipe", {"building_id": building_id, "recipe": recipe})

    def build_conveyor(
        self,
        from_building_id: str,
        to_building_id: str,
        *,
        from_connection: str | None = None,
        to_connection: str | None = None,
        recipe: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "from_building_id": from_building_id,
            "to_building_id": to_building_id,
        }
        if from_connection:
            body["from_connection"] = from_connection
        if to_connection:
            body["to_connection"] = to_connection
        if recipe:
            body["recipe"] = recipe
        return self._request("POST", "/api/physical/conveyor", body)

    def build_wire(
        self,
        from_building_id: str,
        to_building_id: str,
        *,
        from_connection: str | None = None,
        to_connection: str | None = None,
        recipe: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "from_building_id": from_building_id,
            "to_building_id": to_building_id,
        }
        if from_connection:
            body["from_connection"] = from_connection
        if to_connection:
            body["to_connection"] = to_connection
        if recipe:
            body["recipe"] = recipe
        return self._request("POST", "/api/physical/wire", body)

    # Hand-slot equip (C++ hook: POST /api/physical/equip_hand)
    def equip_hand(self, item_name: str) -> dict[str, Any]:
        """Put an inventory item (e.g. "Paleberry", "Beryl Nut", "Bacon Agaric") into the
        pioneer's hand slot (ES_ARMS) through the mod's C++ hook, so a real Left Click
        uses / eats it.

        Returns the mod reply: {"ok": true, "equipped": <item>, "slot": "ES_ARMS",
        "confirmed_in_hand": true, ...} or {"ok": false, "reason": ...}. An older mod
        without the hook answers 404 (status_code 404).
        """
        return self._request("POST", "/api/physical/equip_hand", {"item": str(item_name)})

    def autopilot_pause_settings(
        self,
        paused: bool | None = None,
        auto_pause_on_manual_input: bool | None = None,
    ) -> dict[str, Any]:
        """POST /api/autopilot with {"paused": ..., "auto_pause_on_manual_input": ...}.

        The mod has no separate /api/autopilot/resume route: {"paused": false} resumes.
        Either field may be omitted to leave it unchanged. Used by the Defender to stop
        its own combat movement keys from tripping "Manual movement input detected".
        """
        body: dict[str, Any] = {}
        if paused is not None:
            body["paused"] = bool(paused)
        if auto_pause_on_manual_input is not None:
            body["auto_pause_on_manual_input"] = bool(auto_pause_on_manual_input)
        return self._request("POST", "/api/autopilot", body)

    # Respawn (Satisfactory's own respawn flow via the mod's POST /api/respawn)
    def respawn(self, force: bool = False) -> dict[str, Any]:
        """Trigger Satisfactory's own respawn flow for the pioneer.

        Without force the mod only respawns when the pioneer is dead
        (is_dead / health <= 0 / NeedRespawn). force=True is for lethal-hazard
        stuck recovery: the mod suicides a living pioneer first, then respawns.
        """
        return self._request("POST", "/api/respawn", {"force": bool(force)})

    # Save reload (mod's POST /api/load; needs the mod DLL rebuilt with that route)
    def load_save(self, save_name: str = "zero") -> dict[str, Any]:
        """Reload a save file by name, e.g. the clean "zero" checkpoint outside the drop pod."""
        resp = self._request("POST", "/api/load", {"save": save_name})
        if resp.get("status_code") == 404:
            resp["error"] = "POST /api/load is not in the running mod DLL; rebuild and reload the mod"
        return resp


# --- Auto-respawn decision helper (used by the agent loop; cooldown stops spam) ---
_AUTO_RESPAWN_LAST: dict[str, float] = {"t": float("-inf")}


def _pioneer_is_dead(state: dict[str, Any]) -> bool:
    if not isinstance(state, dict):
        return False
    pioneer = state.get("pioneer")
    if not isinstance(pioneer, dict):
        pioneer = state
    if pioneer.get("is_dead") is True or pioneer.get("is_alive") is False:
        return True
    health = pioneer.get("health")
    try:
        return health is not None and float(health) <= 0.0
    except (TypeError, ValueError):
        return False


def should_auto_respawn(
    state: dict[str, Any],
    cooldown: float = 15.0,
    now: float | None = None,
    stuck_in_lethal_hazard: bool = False,
) -> bool:
    """True when the pioneer should be auto-respawned via POST /api/respawn.

    Triggers on is_dead / is_alive False / health <= 0, or when the caller reports
    the pioneer stuck in a lethal hazard. After returning True it refuses again
    until cooldown seconds have passed, so a slow respawn is never spammed.
    """
    import time

    t = time.monotonic() if now is None else float(now)
    if not (_pioneer_is_dead(state) or stuck_in_lethal_hazard):
        return False
    if t - _AUTO_RESPAWN_LAST["t"] < cooldown:
        return False
    _AUTO_RESPAWN_LAST["t"] = t
    return True


def reset_auto_respawn_cooldown() -> None:
    _AUTO_RESPAWN_LAST["t"] = float("-inf")
