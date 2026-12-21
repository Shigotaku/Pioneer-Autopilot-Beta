r"""Real in-game Resource Scanner ping for Pioneer Autopilot node finding.

Sora: "If you hit B it repings or something." -> every node scan should fire the visible
in-game scanner pulse, not just an invisible API read.

Keybinding facts checked on Sora's PC (Dec 19, 2026):
  * Satisfactory default: V = Resource Scanner (tap = re-ping last resource, hold = resource wheel),
    B = Flashlight. (Satisfactory wiki "Controls"; defaults since patch 0.5.0.0.)
  * %LOCALAPPDATA%\FactoryGame\Saved\Config\Windows\ contains GameUserSettings.ini and
    Engine.ini only; there is no Input.ini and GameUserSettings.ini stores no key bindings
    (only mIntValues such as FG.InputMode). Enhanced Input user settings are not stored in any
    readable text config, so a rebind cannot be confirmed from disk.
  * The mod HTTP API exposes no scanner route (routes: state, chat, command, autopilot, look, mine,
    interact, craft, hub, build, dismantle, conveyor, wire, move, recipes, world/nodes, factory/layout),
    and C++ changes are out of scope for this change.
  => The key is configurable: env PIONEER_SCANNER_KEY, else a binding found in a config file if one
     ever appears, else default V. Sora believes B re-pings; if her game really uses B she can set
     PIONEER_SCANNER_KEY=B.

Safety:
  * A short TAP is sent (never a hold, which would open the resource selection wheel).
  * Cooldown (default 20 s) prevents spamming.
  * The key is only sent when the foreground window belongs to Satisfactory; otherwise the ping is
    skipped and logged, so no key ever lands in another app.
  * Never sends during pytest (PYTEST_CURRENT_TEST) unless a test injects its own sender.
  * PIONEER_SCANNER_PING=0 disables real key sending.
"""

from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULT_SCANNER_KEY = "V"
DEFAULT_CONFIG_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "FactoryGame" / "Saved" / "Config" / "Windows"
DEFAULT_COOLDOWN_S = 20.0

_VK = {chr(c): c for c in range(0x41, 0x5B)}
_VK.update({str(d): 0x30 + d for d in range(10)})


def detect_scanner_key(config_dir: Path | str = DEFAULT_CONFIG_DIR) -> tuple[str, str]:
    """Return (key, evidence)."""
    env = os.environ.get("PIONEER_SCANNER_KEY", "").strip().upper()
    if env:
        return env, "PIONEER_SCANNER_KEY override"
    cfg = Path(config_dir)
    if cfg.is_dir():
        for ini in sorted(cfg.glob("*.ini")):
            try:
                text = ini.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            # e.g. ActionMappings=(ActionName="ResourceScanner",Key=B) or IA_ResourceScanner_Scan ... Key=B
            for line in text.splitlines():
                if re.search(r"Resource_?Scanner", line, re.IGNORECASE):
                    m = re.search(r"Key=([A-Za-z0-9_]+)", line)
                    if m:
                        return m.group(1).upper(), "binding in " + ini.name
    return DEFAULT_SCANNER_KEY, "no binding stored in config files; Satisfactory default V (B is default Flashlight)"


def _foreground_is_satisfactory() -> bool:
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
        import ctypes.wintypes  # noqa: F401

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


def send_key_tap_windows(key: str) -> tuple[bool, str]:
    """Tap a key with SendInput (scan-code based, which Unreal reads) only if Satisfactory is foreground."""
    if sys.platform != "win32":
        return False, "not Windows"
    if not _foreground_is_satisfactory():
        return False, "Satisfactory is not the foreground window; key not sent"
    import ctypes

    vk = _VK.get(key.upper())
    if vk is None:
        return False, "unsupported key " + key
    user32 = ctypes.windll.user32
    scan = user32.MapVirtualKeyW(vk, 0)

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("ki", KEYBDINPUT), ("pad", ctypes.c_ulong * 2)]

    KEYEVENTF_SCANCODE = 0x0008
    KEYEVENTF_KEYUP = 0x0002
    down = INPUT(type=1, ki=KEYBDINPUT(0, scan, KEYEVENTF_SCANCODE, 0, None))
    up = INPUT(type=1, ki=KEYBDINPUT(0, scan, KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, 0, None))
    user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))
    time.sleep(0.06)  # short tap; holding would open the scanner resource wheel
    user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))
    return True, "tapped " + key.upper()


@dataclass
class ScannerPing:
    key: str = ""
    key_evidence: str = ""
    cooldown_s: float = DEFAULT_COOLDOWN_S
    sender: Callable[[str], tuple[bool, str]] | None = None
    clock: Callable[[], float] = time.monotonic
    history: list[dict[str, Any]] = field(default_factory=list)
    _last_ping: float | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.key:
            self.key, self.key_evidence = detect_scanner_key()

    def _real_enabled(self) -> bool:
        if os.environ.get("PIONEER_SCANNER_PING", "1") == "0":
            return False
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        return True

    def ping(self, reason: str = "node scan") -> dict[str, Any]:
        now = self.clock()
        if self._last_ping is not None and now - self._last_ping < self.cooldown_s:
            rec = {"key": self.key, "sent": False, "status": "cooldown", "reason": reason}
            self.history.append(rec)
            return rec
        self._last_ping = now
        if self.sender is not None:
            sent, status = self.sender(self.key)
        elif self._real_enabled():
            sent, status = send_key_tap_windows(self.key)
        else:
            sent, status = False, "real key sending disabled in this process"
        rec = {"key": self.key, "sent": bool(sent), "status": status, "reason": reason}
        self.history.append(rec)
        print("[scanner] resource scanner ping key=" + self.key + " sent=" + str(bool(sent)) + " (" + status + ")", flush=True)
        return rec
