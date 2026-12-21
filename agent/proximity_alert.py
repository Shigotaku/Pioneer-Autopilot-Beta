"""Audible "enemy near" proximity alert with a bounded background screen capture.

Watches the read-only creature telemetry from /api/state (``nearby_creatures`` /
``hostiles``). When a non-passive creature is within close range, has aggro on the
pioneer, or is in Alert/Fight state, it:
  * plays a two-tone Windows chime via ``winsound.Beep`` (audible even if the game is muted),
  * logs ``[alert] ENEMY NEAR: <class> (<dist>m, state=<state>, aggro=<aggro>)``,
  * starts one short screen capture (ffmpeg mp4 if available, otherwise a screenshot burst),
    with a lock so only one capture runs at a time.
A cooldown prevents alert spam. Nothing here touches the game loop.

Standalone watcher:  python -m agent.proximity_alert
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

CREATURE_LIST_KEYS = ("nearby_creatures", "hostiles", "creatures", "nearby_hostiles")
THREAT_STATES = {"alert", "fight"}


def creatures_from_state(state: dict[str, Any]) -> list[dict[str, Any]]:
    pioneer = state.get("pioneer") if isinstance(state.get("pioneer"), dict) else {}
    for container in (state, pioneer):
        for key in CREATURE_LIST_KEYS:
            value = container.get(key)
            if isinstance(value, list):
                return [c for c in value if isinstance(c, dict)]
    return []


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def is_threat(creature: dict[str, Any], close_range_cm: float = 2500.0) -> bool:
    if creature.get("passive") is True or creature.get("hostile") is False:
        return False
    if creature.get("is_dead") is True or creature.get("alive") is False:
        return False
    if _num(creature.get("health"), 1.0) <= 0:
        return False
    dist = _num(creature.get("distance"), float("inf"))
    state = str(creature.get("state") or creature.get("controller_state") or "").lower()
    if dist <= close_range_cm:
        return True
    # Aggro / targeting counts at any distance the bridge reports (bridge caps nearby at 120 m).
    if _num(creature.get("aggro")) > 0 or creature.get("targeting_pioneer") is True:
        return True
    if state in THREAT_STATES and dist <= close_range_cm * 2:
        return True
    return False


def find_threats(state: dict[str, Any], close_range_cm: float = 2500.0) -> list[dict[str, Any]]:
    threats = [c for c in creatures_from_state(state) if is_threat(c, close_range_cm)]
    threats.sort(key=lambda c: _num(c.get("distance"), float("inf")))
    return threats


def describe(creature: dict[str, Any]) -> str:
    name = creature.get("class_name") or creature.get("class") or creature.get("type") or creature.get("id") or "unknown creature"
    dist_m = _num(creature.get("distance"), float("nan")) / 100.0
    state = creature.get("state") or creature.get("controller_state") or "unknown"
    aggro = _num(creature.get("aggro"))
    return f"[alert] ENEMY NEAR: {name} ({dist_m:.1f}m, state={state}, aggro={aggro:g})"


def play_chime() -> None:
    """Two-tone alert. winsound on Windows; terminal bell elsewhere."""
    try:
        import winsound  # type: ignore

        winsound.Beep(1200, 180)
        winsound.Beep(800, 220)
    except Exception:
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception:
            pass


class ScreenCapture:
    """Runs at most one bounded capture at a time in a background thread."""

    def __init__(
        self,
        out_dir: Path,
        duration_s: float = 20.0,
        fps: int = 10,
        ffmpeg: str | None = None,
        runner: Callable[..., Any] | None = None,
        screenshotter: Callable[[Path], None] | None = None,
        burst_interval_s: float = 2.0,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.duration_s = float(duration_s)
        self.fps = int(fps)
        self.ffmpeg = ffmpeg if ffmpeg is not None else shutil.which("ffmpeg")
        self.runner = runner or subprocess.Popen
        self.screenshotter = screenshotter or self._powershell_screenshot
        self.burst_interval_s = float(burst_interval_s)
        self._lock = threading.Lock()
        self._busy = False
        self._thread: threading.Thread | None = None
        self.last_output: Path | None = None

    @property
    def busy(self) -> bool:
        return self._busy

    def start(self, tag: str = "enemy_near") -> Path | None:
        with self._lock:
            if self._busy:
                return None
            self._busy = True
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if self.ffmpeg:
            target = self.out_dir / f"{tag}-{stamp}.mp4"
            thread = threading.Thread(target=self._run_ffmpeg, args=(target,), daemon=True)
        else:
            target = self.out_dir / f"{tag}-{stamp}"
            thread = threading.Thread(target=self._run_burst, args=(target,), daemon=True)
        self.last_output = target
        self._thread = thread
        thread.start()
        return target

    def wait(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _finish(self) -> None:
        with self._lock:
            self._busy = False

    def _run_ffmpeg(self, target: Path) -> None:
        try:
            cmd = [
                self.ffmpeg or "ffmpeg", "-y", "-loglevel", "error",
                "-f", "gdigrab", "-framerate", str(self.fps), "-i", "desktop",
                "-t", str(self.duration_s), "-pix_fmt", "yuv420p", str(target),
            ]
            proc = self.runner(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                proc.wait(timeout=self.duration_s + 30)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            self._finish()

    def _run_burst(self, folder: Path) -> None:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            shots = max(1, int(self.duration_s // self.burst_interval_s))
            for i in range(shots):
                try:
                    self.screenshotter(folder / f"shot-{i:02d}.png")
                except Exception:
                    pass
                if i < shots - 1:
                    time.sleep(self.burst_interval_s)
        finally:
            self._finish()

    @staticmethod
    def _powershell_screenshot(path: Path) -> None:
        if sys.platform != "win32":
            return
        script = (
            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
            "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
            "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height; "
            "$g=[System.Drawing.Graphics]::FromImage($bmp); "
            "$g.CopyFromScreen($b.Location,[System.Drawing.Point]::Empty,$b.Size); "
            f"$bmp.Save('{path}',[System.Drawing.Imaging.ImageFormat]::Png); $g.Dispose(); $bmp.Dispose()"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


class ProximityAlert:
    def __init__(
        self,
        cooldown_s: float = 15.0,
        close_range_cm: float = 2500.0,
        chime: Callable[[], None] | None = None,
        capture: ScreenCapture | None = None,
        log: Callable[[str], None] | None = print,
        clock: Callable[[], float] = time.monotonic,
        async_chime: bool = True,
    ) -> None:
        self.cooldown_s = float(cooldown_s)
        self.close_range_cm = float(close_range_cm)
        self.chime = chime or play_chime
        self.capture = capture
        self.log = log
        self.clock = clock
        self.async_chime = async_chime
        self.last_alert_t: float | None = None
        self.alert_count = 0

    def check(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """Return the threat that triggered an alert, or None."""
        pioneer = state.get("pioneer") if isinstance(state.get("pioneer"), dict) else {}
        if pioneer.get("is_dead") is True or _num(pioneer.get("health"), 1.0) <= 0:
            return None
        threats = find_threats(state, self.close_range_cm)
        if not threats:
            return None
        now = self.clock()
        if self.last_alert_t is not None and (now - self.last_alert_t) < self.cooldown_s:
            return None
        self.last_alert_t = now
        self.alert_count += 1
        top = threats[0]
        if self.log:
            self.log(describe(top))
        if self.async_chime:
            try:
                threading.Thread(target=self.chime, daemon=True).start()
            except Exception:
                pass
        else:
            try:
                self.chime()
            except Exception:
                pass
        if self.capture is not None:
            self.capture.start()
        return top


def _fetch(url: str) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(description="Enemy-near chime + screen capture watcher.")
    ap.add_argument("--state-url", default="http://127.0.0.1:8090/api/state")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--cooldown", type=float, default=15.0)
    ap.add_argument("--close-range", type=float, default=2500.0)
    ap.add_argument("--capture-dir", default=str(root.parent / "captures"))
    ap.add_argument("--capture-seconds", type=float, default=20.0)
    ap.add_argument("--no-capture", action="store_true")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)

    capture = None if args.no_capture else ScreenCapture(Path(args.capture_dir), duration_s=args.capture_seconds)
    alert = ProximityAlert(cooldown_s=args.cooldown, close_range_cm=args.close_range, capture=capture)
    while True:
        state = _fetch(args.state_url)
        if state:
            alert.check(state)
        if args.once:
            return 0
        time.sleep(max(0.2, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
