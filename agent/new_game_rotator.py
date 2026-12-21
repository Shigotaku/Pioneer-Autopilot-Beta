"""Rotating starting-biome new-game helper for PioneerAutopilot stress tests.

Cycles Satisfactory's four starting areas on each death/reset:
    Grass Fields -> Rocky Desert -> Northern Forest -> Dune Desert -> (wrap)

Everything that decides *what* to click is pure and testable
(``BiomeRotator.get_click_plan``). Real mouse/keyboard input only happens in
``run_ui_new_game`` when ``dry_run=False`` *and* the process is on Windows *and*
Satisfactory is the foreground window.

Skip Intro policy (Sora's requirement): the plan NEVER clicks the "Skip Intro"
checkbox and never touches Mod Savegame Settings / Game Modes. Skip Intro stays
UNCHECKED, so every new game starts with the normal onboarding and natural
progression (no Tier 1 starter unlocks). The plan carries an explicit no-op
leave_unchecked step for the Skip Intro checkbox so this is visible in
dry runs and verifiable in tests.

In-game cutscene skip: after Start Game, once the drop-pod intro sequence is
running, holding Space skips ONLY the landing cutscene. It does not skip the
Tier 0 onboarding and grants no starter items. The menu Skip Intro checkbox is
still never clicked.

Post-spawn starter check: right after the cutscene skip / spawn, the pioneer
inventory is read from /api/state (127.0.0.1:8090) before anything else. Only
fresh Tier 0 contents (empty, Xeno-Zapper, HUB Parts) count as clean. Any Tier 1
starter-bundle item (Portable Miner, Iron Plate, Concrete, Iron Rod, Wire,
Cable, Reinforced Iron Plate, ...) means Skip Intro granted unlocks: the result
is clean_starter=False and the CLI exits non-zero.

CLI (dry-run by default; never sends input unless ``--execute`` is given)::

    python -m agent.new_game_rotator --status
    python -m agent.new_game_rotator --next
    python -m agent.new_game_rotator --dry-run [--screen 2560x1440] [--biome dune_desert]
    python -m agent.new_game_rotator --enable-stress-test
    python -m agent.new_game_rotator --disable-stress-test
    python -m agent.new_game_rotator --advance [OUTCOME]      # rotate without UI
    python -m agent.new_game_rotator --execute               # real clicks (Windows only)
    python -m agent.new_game_rotator --execute --advance-on-success
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

BIOME_ORDER: tuple[str, ...] = ("grass_fields", "rocky_desert", "northern_forest", "dune_desert")

BIOME_LABELS: dict[str, str] = {
    "grass_fields": "Grass Fields",
    "rocky_desert": "Rocky Desert",
    "northern_forest": "Northern Forest",
    "dune_desert": "Dune Desert",
}

BIOME_NAME_TOKENS: dict[str, str] = {
    "grass_fields": "GrassFields",
    "rocky_desert": "RockyDesert",
    "northern_forest": "NorthernForest",
    "dune_desert": "DuneDesert",
}

# Reference resolution the ratios were measured at (1920x1080 screenshots of the
# Satisfactory 1.2.5 main menu and the New Game / starting-area screen).
REFERENCE_WIDTH = 1920
REFERENCE_HEIGHT = 1080

# Normalized (rx, ry) positions.
UI_RATIOS: dict[str, tuple[float, float]] = {
    "new_game": (120 / 1920, 182 / 1080),       # left menu "New Game"
    "biome_card_0": (748 / 1920, 330 / 1080),   # Grass Fields card
    "biome_card_1": (1023 / 1920, 330 / 1080),  # Rocky Desert card
    "biome_card_2": (1298 / 1920, 330 / 1080),  # Northern Forest card
    "biome_card_3": (1573 / 1920, 330 / 1080),  # Dune Desert card
    "session_name": (1160 / 1920, 666 / 1080),  # "Enter Name..." field
    "skip_intro": (909 / 1920, 744 / 1080),     # Skip Intro checkbox - NEVER clicked (must stay unchecked)
    "start_game": (1160 / 1920, 805 / 1080),    # "Start Game" button
}

DEFAULT_STATE_PATH = Path(__file__).resolve().parent.parent / "agent_state" / "biome_rotation.json"
SESSION_PREFIX = "Autopilot"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_state() -> dict[str, Any]:
    return {"next_index": 0, "history": [], "enabled": False}


class BiomeRotator:
    """Persistent Grass Fields -> Rocky Desert -> Northern Forest -> Dune Desert rotation."""

    def __init__(self, state_path: str | os.PathLike[str] | None = None) -> None:
        self.state_path = Path(state_path) if state_path is not None else DEFAULT_STATE_PATH

    # persistence -------------------------------------------------------------
    def load(self) -> dict[str, Any]:
        state = default_state()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return state
        if not isinstance(raw, dict):
            return state
        try:
            idx = int(raw.get("next_index", 0))
        except (TypeError, ValueError):
            idx = 0
        state["next_index"] = idx % len(BIOME_ORDER)
        hist = raw.get("history", [])
        state["history"] = [h for h in hist if isinstance(h, dict)] if isinstance(hist, list) else []
        state["enabled"] = bool(raw.get("enabled", False))
        return state

    def save(self, state: dict[str, Any]) -> None:
        """Atomic write: temp file in the same folder, then os.replace."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".biome_rotation.", suffix=".tmp", dir=str(self.state_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.state_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # queries -----------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.load()["enabled"])

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        state = self.load()
        state["enabled"] = bool(enabled)
        self.save(state)
        return state

    def peek_next(self) -> dict[str, Any]:
        """Biome for the next new game (does not change state)."""
        state = self.load()
        idx = state["next_index"]
        biome = BIOME_ORDER[idx]
        run_number = len(state["history"]) + 1
        return {
            "index": idx,
            "biome": biome,
            "label": BIOME_LABELS[biome],
            "run_number": run_number,
            "session_name": self.build_session_name(biome, run_number),
            "enabled": state["enabled"],
        }

    def advance(self, outcome: str = "death", session_name: str | None = None,
                timestamp: str | None = None) -> dict[str, Any]:
        """Record the current next biome with ``outcome`` and rotate to the following one.

        Returns the history entry written. Wraps from Dune Desert to Grass Fields.
        """
        state = self.load()
        idx = state["next_index"]
        biome = BIOME_ORDER[idx]
        run_number = len(state["history"]) + 1
        entry = {
            "timestamp": timestamp or _utc_now_iso(),
            "biome": biome,
            "session_name": session_name or self.build_session_name(biome, run_number),
            "outcome": str(outcome),
            "run_number": run_number,
        }
        state["history"].append(entry)
        state["next_index"] = (idx + 1) % len(BIOME_ORDER)
        self.save(state)
        return entry

    @staticmethod
    def build_session_name(biome: str, run_number: int) -> str:
        """e.g. ``Autopilot_RockyDesert_2``."""
        if biome not in BIOME_NAME_TOKENS:
            raise ValueError(f"unknown biome {biome!r}")
        return f"{SESSION_PREFIX}_{BIOME_NAME_TOKENS[biome]}_{int(run_number)}"

    # click plan --------------------------------------------------------------
    def get_click_plan(self, screen_w: int = REFERENCE_WIDTH, screen_h: int = REFERENCE_HEIGHT,
                       biome: str | None = None, session_name: str | None = None) -> list[dict[str, Any]]:
        """Pure list of UI steps to start a new game in ``biome`` (default: next biome).

        Steps: click New Game, click biome card, click session name, select existing
        text, leave Skip Intro UNCHECKED (no-op step, never clicked), click Start Game. Pixels are the
        normalized ratios scaled to ``screen_w`` x ``screen_h``.
        """
        screen_w, screen_h = int(screen_w), int(screen_h)
        if screen_w <= 0 or screen_h <= 0:
            raise ValueError("screen size must be positive")
        nxt = self.peek_next()
        if biome is None:
            biome, idx = nxt["biome"], nxt["index"]
        else:
            if biome not in BIOME_ORDER:
                raise ValueError(f"unknown biome {biome!r}")
            idx = BIOME_ORDER.index(biome)
        if session_name is None:
            session_name = nxt["session_name"] if biome == nxt["biome"] else self.build_session_name(biome, nxt["run_number"])

        def pt(key: str) -> dict[str, Any]:
            rx, ry = UI_RATIOS[key]
            return {"rx": round(rx, 6), "ry": round(ry, 6),
                    "x": int(round(rx * screen_w)), "y": int(round(ry * screen_h))}

        return [
            {"step": 1, "action": "click", "target": "new_game", **pt("new_game"), "wait_after_s": 1.5},
            {"step": 2, "action": "click", "target": f"biome_card_{idx}", "biome": biome,
             "label": BIOME_LABELS[biome], **pt(f"biome_card_{idx}"), "wait_after_s": 0.6},
            {"step": 3, "action": "click", "target": "session_name", **pt("session_name"), "wait_after_s": 0.3},
            {"step": 4, "action": "select_all", "target": "session_name", "keys": ["ctrl", "a"], "wait_after_s": 0.1},
            {"step": 5, "action": "type", "target": "session_name", "text": session_name, "wait_after_s": 0.3},
            {"step": 6, "action": "leave_unchecked", "target": "skip_intro", **pt("skip_intro"), "wait_after_s": 0.0,
             "note": "Skip Intro must stay UNCHECKED: natural onboarding and progression, no Tier 1 unlocks. "
                     "This step never clicks."},
            {"step": 7, "action": "click", "target": "start_game", **pt("start_game"), "wait_after_s": 1.5},
            {"step": 8, "action": "confirm", "target": "confirm_dialog", "key": "enter", "wait_after_s": 0.0,
             "note": "accepts a Start Game confirmation dialog if one appears"},
        ]

    def get_post_start_plan(self, skip_cutscene: bool = True) -> list[dict[str, Any]]:
        """Steps that run after Start Game (+ Confirm): in-game cutscene skip, then starter check."""
        steps: list[dict[str, Any]] = []
        if skip_cutscene:
            steps.append({"step": 9, "action": "skip_cutscene", "target": "drop_pod_cutscene", "key": "space",
                          "hold_s": CUTSCENE_HOLD_S,
                          "note": "hold Space during the drop-pod landing cutscene only; never clicks the menu "
                                  "Skip Intro checkbox, never opens Pause/Load menus"})
        steps.append({"step": 10, "action": "verify_starter", "target": "api_state",
                      "note": "read /api/state inventory before anything else; Tier 1 starter gear => halt"})
        return steps


# --- Windows input (only used when dry_run=False) ----------------------------------


def foreground_is_satisfactory() -> bool:
    if sys.platform != "win32":
        return False
    import ctypes

    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        buf = ctypes.create_unicode_buffer(512)
        size = ctypes.c_ulong(512)
        ok = ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
        ctypes.windll.kernel32.CloseHandle(h)
        return bool(ok) and "factorygame" in buf.value.lower()
    except Exception:
        return False


def detect_screen_size() -> tuple[int, int]:
    """Primary screen size on Windows; reference 1920x1080 elsewhere."""
    if sys.platform == "win32":
        try:
            import ctypes

            user32 = ctypes.windll.user32
            w, h = int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
            if w > 0 and h > 0:
                return w, h
        except Exception:
            pass
    return REFERENCE_WIDTH, REFERENCE_HEIGHT


class _WindowsInput:
    """ctypes user32 wrapper: SetCursorPos + mouse_event clicks, SendInput keys/text."""

    def __init__(self) -> None:
        import ctypes

        self.ctypes = ctypes
        self.user32 = ctypes.windll.user32
        c = ctypes

        class KEYBDINPUT(c.Structure):
            _fields_ = [("wVk", c.c_ushort), ("wScan", c.c_ushort), ("dwFlags", c.c_ulong),
                        ("time", c.c_ulong), ("dwExtraInfo", c.c_size_t)]

        class MOUSEINPUT(c.Structure):
            _fields_ = [("dx", c.c_long), ("dy", c.c_long), ("mouseData", c.c_ulong),
                        ("dwFlags", c.c_ulong), ("time", c.c_ulong), ("dwExtraInfo", c.c_size_t)]

        class _U(c.Union):
            _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

        class INPUT(c.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", c.c_ulong), ("u", _U)]

        self.KEYBDINPUT, self.INPUT = KEYBDINPUT, INPUT

    def click(self, x: int, y: int) -> None:
        self.user32.SetCursorPos(int(x), int(y))
        time.sleep(0.08)
        self.user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
        time.sleep(0.05)
        self.user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP

    def _send(self, inputs: list[Any]) -> None:
        arr = (self.INPUT * len(inputs))(*inputs)
        self.user32.SendInput(len(inputs), arr, self.ctypes.sizeof(self.INPUT))

    def _key(self, vk: int = 0, up: bool = False, unicode_char: str | None = None) -> Any:
        KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, KEYEVENTF_SCANCODE = 0x0002, 0x0004, 0x0008
        inp = self.INPUT(type=1)  # INPUT_KEYBOARD
        if unicode_char is not None:
            inp.ki = self.KEYBDINPUT(0, ord(unicode_char), KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0), 0, 0)
        else:
            scan = self.user32.MapVirtualKeyW(vk, 0)
            inp.ki = self.KEYBDINPUT(vk, scan, KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0), 0, 0)
        return inp

    def select_all(self) -> None:
        VK_CONTROL, VK_A = 0x11, 0x41
        self._send([self._key(VK_CONTROL), self._key(VK_A), self._key(VK_A, up=True), self._key(VK_CONTROL, up=True)])

    def press_enter(self) -> None:
        VK_RETURN = 0x0D
        self._send([self._key(VK_RETURN), self._key(VK_RETURN, up=True)])

    def hold_space(self, seconds: float) -> None:
        VK_SPACE = 0x20
        self._send([self._key(VK_SPACE)])
        try:
            time.sleep(max(0.0, float(seconds)))
        finally:
            self._send([self._key(VK_SPACE, up=True)])

    def type_text(self, text: str) -> None:
        for ch in text:
            self._send([self._key(unicode_char=ch), self._key(up=True, unicode_char=ch)])
            time.sleep(0.03)


def run_ui_new_game(plan: list[dict[str, Any]], dry_run: bool = True,
                    foreground_check: Callable[[], bool] | None = None,
                    input_backend: Any | None = None,
                    sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Execute a click plan. Safe by default: ``dry_run=True`` never touches input.

    Real input is sent only when ``dry_run=False``, the OS is Windows (or a test
    backend is injected), and Satisfactory is the foreground window (checked
    before every step).
    """
    described: list[str] = []
    for s in plan:
        if s["action"] == "click":
            described.append(f"click {s['target']} at ({s['x']}, {s['y']})")
        elif s["action"] == "type":
            described.append(f"type {s['text']!r}")
        elif s["action"] == "select_all":
            described.append("press Ctrl+A")
        elif s["action"] == "leave_unchecked":
            described.append(f"leave {s['target']} unchecked (no click)")
        elif s["action"] == "confirm":
            described.append("press Enter (confirm Start Game if a dialog appears)")
        else:
            described.append(str(s.get("action")))
    if dry_run:
        return {"executed": False, "dry_run": True, "reason": "dry run; no input sent", "steps": described}
    if sys.platform != "win32" and input_backend is None:
        return {"executed": False, "dry_run": False, "reason": "not Windows; no input sent", "steps": described}
    check = foreground_check or foreground_is_satisfactory
    backend = input_backend or _WindowsInput()
    done: list[str] = []
    for s, d in zip(plan, described):
        if not check():
            return {"executed": False, "dry_run": False,
                    "reason": "Satisfactory is not the foreground window; stopped before: " + d,
                    "steps": done}
        action = s["action"]
        if action == "click":
            backend.click(s["x"], s["y"])
        elif action == "select_all":
            backend.select_all()
        elif action == "type":
            backend.type_text(s["text"])
        elif action == "confirm":
            if hasattr(backend, "press_enter"):
                backend.press_enter()
        # "leave_unchecked" is intentionally a no-op: Skip Intro is never clicked.
        done.append(d)
        wait = float(s.get("wait_after_s", 0.0) or 0.0)
        if wait > 0:
            sleep(wait)
    return {"executed": True, "dry_run": False, "reason": "plan executed", "steps": done}


# --- In-game cutscene skip + post-spawn starter check -------------------------------

CUTSCENE_HOLD_S = 3.0          # hold Space this long to skip the drop-pod landing cutscene
CUTSCENE_WAIT_S = 12.0         # fallback wait after Start Game when /api/state cannot be polled
CUTSCENE_POLL_TIMEOUT_S = 90.0  # give loading this long to reach the intro sequence
SPAWN_POLL_TIMEOUT_S = 60.0
DEFAULT_API = "http://127.0.0.1:8090"

# Fresh Tier 0 start: nothing, or only the Xeno-Zapper and HUB Parts.
TIER0_ALLOWED = {
    "xenozapper", "xeno zapper", "desc_stunspear", "stunspear",
    "hubparts", "hub parts", "desc_hubparts",
}
# Tier 1 starter bundle granted when the menu Skip Intro box is checked.
TIER1_STARTER_ITEMS = {
    "portableminer", "portable miner", "desc_portableminer",
    "ironplate", "iron plate", "desc_ironplate",
    "concrete", "desc_cement",
    "ironrod", "iron rod", "desc_ironrod",
    "wire", "desc_wire",
    "cable", "desc_cable",
    "reinforcedironplate", "reinforced iron plate", "desc_ironplatereinforced",
}


def _norm_item(name: Any) -> str:
    s = str(name or "").strip().lower()
    if s.endswith("_c"):
        s = s[:-2]
    return s


def _compact(name: str) -> str:
    return name.replace(" ", "").replace("-", "").replace("_", "")


def fetch_api_state(base_url: str = DEFAULT_API, timeout: float = 3.0) -> dict[str, Any] | None:
    """GET /api/state (read-only). Returns None if the mod API is unreachable."""
    import json as _json
    import urllib.request

    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/api/state", timeout=timeout) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _inventory_of(state: dict[str, Any]) -> list[Any] | None:
    pioneer = state.get("pioneer")
    if isinstance(pioneer, dict) and "inventory" in pioneer:
        inv = pioneer.get("inventory")
    elif "inventory" in state:
        inv = state.get("inventory")
    else:
        return None
    if isinstance(inv, dict):  # {name: amount}
        return [{"item": k, "amount": v} for k, v in inv.items() if v]
    return inv if isinstance(inv, list) else None


def check_clean_starter(state: dict[str, Any] | None) -> dict[str, Any]:
    """Classify the post-spawn inventory.

    clean_starter is True only when the inventory was readable and holds nothing
    beyond fresh Tier 0 items (empty, Xeno-Zapper, HUB Parts). Any Tier 1
    starter-bundle item, or any other unexpected item, makes it False.
    """
    if not isinstance(state, dict):
        return {"clean_starter": False, "unexpected_items": [], "inventory": [], "onboarding_step": None,
                "reason": "no /api/state available; cannot verify starter inventory"}
    onboarding = state.get("onboarding_step")
    inv = _inventory_of(state)
    if inv is None:
        return {"clean_starter": False, "unexpected_items": [], "inventory": [], "onboarding_step": onboarding,
                "reason": "inventory missing from /api/state; cannot verify"}
    names: list[str] = []
    unexpected: list[str] = []
    tier1: list[str] = []
    allowed = {_compact(a) for a in TIER0_ALLOWED}
    bad = {_compact(a) for a in TIER1_STARTER_ITEMS}
    for entry in inv:
        if isinstance(entry, dict):
            raw = entry.get("item") or entry.get("name") or entry.get("class") or ""
            cls = entry.get("class") or ""
            try:
                if float(entry.get("amount", 1)) <= 0:
                    continue
            except (TypeError, ValueError):
                pass
        else:
            raw, cls = entry, ""
        label = str(raw)
        names.append(label)
        keys = {_compact(_norm_item(raw)), _compact(_norm_item(cls))}
        if keys & bad:
            tier1.append(label)
            unexpected.append(label)
        elif not (keys & allowed):
            unexpected.append(label)
    clean = not unexpected
    if clean:
        reason = "clean Tier 0 start: " + (", ".join(names) if names else "empty inventory")
    elif tier1:
        reason = "Tier 1 starter gear present (Skip Intro unlocks suspected): " + ", ".join(tier1)
    else:
        reason = "unexpected items in starter inventory: " + ", ".join(unexpected)
    return {"clean_starter": clean, "unexpected_items": unexpected, "inventory": names,
            "onboarding_step": onboarding, "reason": reason}


def _pioneer_present(state: dict[str, Any] | None) -> bool:
    if not isinstance(state, dict):
        return False
    pioneer = state.get("pioneer")
    if isinstance(pioneer, dict):
        if pioneer.get("present") is False:
            return False
        return "inventory" in pioneer or pioneer.get("present") is True
    return "inventory" in state


def skip_cutscene(dry_run: bool = True, hold_s: float = CUTSCENE_HOLD_S,
                  state_fetcher: Callable[[], dict[str, Any] | None] | None = None,
                  foreground_check: Callable[[], bool] | None = None,
                  input_backend: Any | None = None,
                  sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Skip ONLY the in-game drop-pod landing cutscene by holding Space.

    Waits until /api/state reports the intro sequence (onboarding_step == "intro")
    or the pioneer is present; if the API is unreachable it falls back to a fixed
    wait. Never clicks the menu Skip Intro checkbox and never sends Escape.
    Dry-run sends nothing.
    """
    if dry_run:
        return {"executed": False, "dry_run": True,
                "reason": "dry run; would wait for the drop-pod cutscene then hold Space %.1fs" % hold_s}
    if sys.platform != "win32" and input_backend is None:
        return {"executed": False, "dry_run": False, "reason": "not Windows; no input sent"}
    waited = "fixed wait"
    if state_fetcher is not None:
        start = clock()
        api_seen = False
        while clock() - start < CUTSCENE_POLL_TIMEOUT_S:
            st = state_fetcher()
            if st is not None:
                api_seen = True
                step = str(st.get("onboarding_step", "")).lower()
                if step == "intro" or _pioneer_present(st):
                    waited = "/api/state onboarding_step=" + (step or "n/a")
                    break
            elif not api_seen and clock() - start > 5.0:
                break
            sleep(1.0)
        if not api_seen:
            sleep(CUTSCENE_WAIT_S)
    else:
        sleep(CUTSCENE_WAIT_S)
    check = foreground_check or foreground_is_satisfactory
    if not check():
        return {"executed": False, "dry_run": False,
                "reason": "Satisfactory is not the foreground window; Space not sent"}
    backend = input_backend or _WindowsInput()
    backend.hold_space(hold_s)
    return {"executed": True, "dry_run": False, "reason": "held Space %.1fs (%s)" % (hold_s, waited)}


def verify_starter_after_spawn(state_fetcher: Callable[[], dict[str, Any] | None] | None = None,
                               timeout_s: float = SPAWN_POLL_TIMEOUT_S,
                               sleep: Callable[[float], None] = time.sleep,
                               clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Poll /api/state until the pioneer is spawned, then classify the starter inventory."""
    fetch = state_fetcher or fetch_api_state
    start = clock()
    state = None
    while True:
        st = fetch()
        if _pioneer_present(st):
            state = st
            break
        if clock() - start >= timeout_s:
            state = st
            break
        sleep(1.0)
    return check_clean_starter(state)


# --- Death / reset watcher --------------------------------------------------------


def pioneer_is_dead(state: dict[str, Any]) -> bool:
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


@dataclass
class DeathResetWatcher:
    """Decides what happens when the pioneer dies.

    - stress test disabled: returns ``"respawn"`` once per death, meaning the
      caller keeps using the normal ``POST /api/respawn`` flow (untouched).
    - stress test enabled (persisted ``enabled`` flag, or the
      ``stress_test_rotate_on_death`` override): returns ``"rotate"`` once per
      death, records it via ``rotator.advance("death")`` and calls
      ``on_rotate(next_biome_info)`` so the caller can go back to the main menu
      and start the next biome.

    A death is counted once: the watcher re-arms only after the pioneer is seen
    alive again, and never triggers twice within ``cooldown`` seconds.
    """

    rotator: BiomeRotator
    cooldown: float = 20.0
    on_rotate: Callable[[dict[str, Any]], Any] | None = None
    stress_test_rotate_on_death: bool | None = None  # None = use persisted flag
    _dead_latched: bool = False
    _last_trigger: float = float("-inf")

    def _enabled(self) -> bool:
        if self.stress_test_rotate_on_death is None:
            return self.rotator.enabled
        return bool(self.stress_test_rotate_on_death)

    def observe(self, state: dict[str, Any], now: float | None = None) -> str:
        """Feed one game-state sample; returns "none", "respawn" or "rotate"."""
        t = time.monotonic() if now is None else float(now)
        if not pioneer_is_dead(state):
            self._dead_latched = False
            return "none"
        if self._dead_latched or t - self._last_trigger < self.cooldown:
            return "none"
        self._dead_latched = True
        self._last_trigger = t
        if not self._enabled():
            return "respawn"
        self.rotator.advance(outcome="death")
        if self.on_rotate is not None:
            self.on_rotate(self.rotator.peek_next())
        return "rotate"


# --- CLI --------------------------------------------------------------------------


def _print_plan(plan: list[dict[str, Any]]) -> None:
    for s in plan:
        if s["action"] == "click":
            extra = f" [{s['label']}]" if "label" in s else ""
            print(f"  {s['step']}. click {s['target']}{extra} -> ({s['x']}, {s['y']})  ratio=({s['rx']}, {s['ry']})")
        elif s["action"] == "type":
            print(f"  {s['step']}. type {s['text']!r}")
        elif s["action"] == "leave_unchecked":
            print(f"  {s['step']}. leave {s['target']} UNCHECKED (never clicked; natural progression)")
        elif s["action"] == "confirm":
            print(f"  {s['step']}. press Enter (confirm Start Game if a dialog appears)")
        elif s["action"] == "skip_cutscene":
            print(f"  {s['step']}. skip_cutscene: hold Space {s['hold_s']:.1f}s during the drop-pod cutscene "
                  "(in-game only; menu Skip Intro stays unchecked)")
        elif s["action"] == "verify_starter":
            print(f"  {s['step']}. verify_starter: read /api/state inventory; halt if Tier 1 starter gear is present")
        else:
            print(f"  {s['step']}. {s['action']}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m agent.new_game_rotator",
                                description="Rotate Satisfactory starting biomes for stress tests (dry-run by default).")
    p.add_argument("--state", default=None, help="rotation state file (default agent_state/biome_rotation.json)")
    p.add_argument("--status", action="store_true", help="show rotation state and history")
    p.add_argument("--next", action="store_true", help="show the next biome and its session name")
    p.add_argument("--dry-run", action="store_true", help="print the click plan without sending input (default)")
    p.add_argument("--execute", action="store_true", help="really click through New Game (Windows, Satisfactory focused)")
    p.add_argument("--advance-on-success", action="store_true",
                   help="with --execute, record the started biome (outcome 'started') and rotate")
    p.add_argument("--advance", metavar="OUTCOME", nargs="?", const="manual", default=None,
                   help="record the next biome with OUTCOME and rotate (no UI)")
    p.add_argument("--enable-stress-test", action="store_true")
    p.add_argument("--disable-stress-test", action="store_true")
    p.add_argument("--biome", choices=BIOME_ORDER, default=None, help="plan for a specific biome instead of next")
    p.add_argument("--screen", default=None, help="WxH to scale the plan to (default: detected screen)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--no-skip-cutscene", action="store_true",
                   help="do not hold Space to skip the in-game drop-pod cutscene after Start Game")
    p.add_argument("--no-verify-starter", action="store_true",
                   help="skip the post-spawn Tier 0 starter inventory check")
    p.add_argument("--check-starter", action="store_true",
                   help="only run the post-spawn starter inventory check against /api/state (read-only)")
    p.add_argument("--api", default=DEFAULT_API, help="mod API base URL (default http://127.0.0.1:8090)")
    a = p.parse_args(argv)

    if a.enable_stress_test and a.disable_stress_test:
        p.error("choose only one of --enable-stress-test / --disable-stress-test")
    if a.execute and a.dry_run:
        p.error("--execute and --dry-run are exclusive")

    rot = BiomeRotator(a.state)
    if a.enable_stress_test:
        rot.set_enabled(True)
        print("stress-test biome rotation: ENABLED")
    if a.disable_stress_test:
        rot.set_enabled(False)
        print("stress-test biome rotation: DISABLED")
    if a.advance is not None:
        entry = rot.advance(outcome=a.advance)
        print("advanced past", entry["biome"], f"({entry['outcome']})")

    if a.screen:
        try:
            w, h = (int(v) for v in a.screen.lower().split("x"))
        except ValueError:
            p.error("--screen must look like 1920x1080")
    else:
        w, h = detect_screen_size()

    if a.status:
        st = rot.load()
        nxt = rot.peek_next()
        if a.json:
            print(json.dumps({"state_path": str(rot.state_path), **st, "next": nxt}, indent=2))
        else:
            print(f"state file: {rot.state_path}")
            print(f"stress-test rotation enabled: {st['enabled']}")
            print(f"next biome: {nxt['label']} (index {nxt['index']}), session name {nxt['session_name']}")
            print(f"history entries: {len(st['history'])}")
            for hst in st["history"][-8:]:
                print(f"  {hst.get('timestamp')}  {hst.get('biome')}  {hst.get('session_name')}  {hst.get('outcome')}")
        return 0

    if a.check_starter:
        res = verify_starter_after_spawn(lambda: fetch_api_state(a.api), timeout_s=5.0)
        print(json.dumps(res, indent=2) if a.json else
              "clean_starter=%s  %s" % (res["clean_starter"], res["reason"])
              + ("  onboarding_step=%s" % res["onboarding_step"] if res.get("onboarding_step") else ""))
        return 0 if res["clean_starter"] else 3

    if a.next:
        nxt = rot.peek_next()
        print(json.dumps(nxt, indent=2) if a.json else
              f"next biome: {nxt['label']} (index {nxt['index']}), session name {nxt['session_name']}")
        return 0

    flags_only = (a.enable_stress_test or a.disable_stress_test or a.advance is not None) and not (a.execute or a.dry_run)
    if flags_only:
        return 0

    plan = rot.get_click_plan(w, h, biome=a.biome)
    post = rot.get_post_start_plan(skip_cutscene=not a.no_skip_cutscene)
    if a.no_verify_starter:
        post = [s for s in post if s["action"] != "verify_starter"]
    dry = not a.execute
    if not a.json:
        print(f"click plan for {w}x{h} ({'DRY RUN' if dry else 'EXECUTE'}):")
        _print_plan(plan)
        _print_plan(post)
    res = run_ui_new_game(plan, dry_run=dry)
    if not a.json:
        print("result:", res["reason"])
    code = 0 if (dry or res["executed"]) else 1
    cut = None
    starter = None
    proceed = dry or res["executed"]
    fetcher = lambda: fetch_api_state(a.api)
    if proceed and not a.no_skip_cutscene:
        cut = skip_cutscene(dry_run=dry, state_fetcher=None if dry else fetcher)
        if not a.json:
            print("cutscene:", cut["reason"])
    if proceed and not a.no_verify_starter:
        if dry:
            starter = {"clean_starter": None, "reason": "dry run; starter check not performed"}
        else:
            starter = verify_starter_after_spawn(fetcher)
            if not starter["clean_starter"]:
                code = 3
        if not a.json:
            print("starter check: clean_starter=%s  %s" % (starter["clean_starter"], starter["reason"]))
            if starter.get("unexpected_items"):
                print("  unexpected items:", ", ".join(starter["unexpected_items"]))
    if a.json:
        print(json.dumps({"plan": plan, "post_start": post, "result": res, "cutscene": cut,
                          "starter_check": starter}, indent=2))
    if res["executed"] and a.advance_on_success and (a.biome is None or a.biome == rot.peek_next()["biome"]):
        rot.advance(outcome="started")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
