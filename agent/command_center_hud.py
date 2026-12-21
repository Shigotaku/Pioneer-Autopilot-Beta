r"""PioneerAutopilot Command Center HUD: tiny always-on-top, semi-transparent, buttons only.

Stdlib only, fully offline. Talks to 127.0.0.1:8090 (Agent 1) and 127.0.0.1:8093 (Agent 2 buddy).
Run from the repo root: python -m agent.command_center_hud
"""
from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from datetime import datetime
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # repo root
A1 = ROOT
A2 = Path(os.environ.get("PIONEER_AGENT2_DIR", str(ROOT / "agent2-checkout")))
PY = A1 / ".venv" / "Scripts" / "python.exe"
STATE1 = A1 / "agent_state"
PROFILE = STATE1 / "learned_profile.json"
LEADERBOARD = STATE1 / "run_leaderboard.jsonl"
SAVED = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "FactoryGame" / "Saved"
GAME_LOG = SAVED / "Logs" / "FactoryGame.log"
PORTS = {8090: "Agent 1", 8093: "Agent 2"}
ALPHAS = (0.72, 0.45, 0.95)
BG, FG, BTN = "#101418", "#f2f2f2", "#26303a"
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW


def api(port: int, path: str, body: dict | None = None, timeout: float = 4.0):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data,
        headers={"Content-Type": "application/json"}, method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}") | {"http_status": e.code}
        except Exception:
            return {"ok": False, "http_status": e.code}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def agent_procs() -> list[dict]:
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'agent\\.main' -and "
          "$_.Name -match 'python' } | Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                         creationflags=NO_WINDOW, timeout=20).stdout.strip()
    if not out:
        return []
    data = json.loads(out)
    return data if isinstance(data, list) else [data]


def current_save_name() -> str | None:
    """Active save name: uses the last LoadMap's loadgame=, or newest .sav written after a New Game LoadMap."""
    from datetime import timezone
    try:
        lines = GAME_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    last_map = None
    for line in lines:
        if "LogLoad: LoadMap:" in line and "Persistent_Level" in line:
            last_map = line
    if not last_map:
        return None
    ts_m = re.match(r"\[(\d{4}\.\d{2}\.\d{2}-\d{2}\.\d{2}\.\d{2})", last_map)
    map_ts = 0.0
    if ts_m:
        try:
            map_ts = datetime.strptime(ts_m.group(1), "%Y.%m.%d-%H.%M.%S").replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            map_ts = 0.0
    m = re.search(r"loadgame=([^?&\r\n]+)", last_map)
    saves = sorted((SAVED / "SaveGames").glob("*/*.sav"), key=lambda p: p.stat().st_mtime, reverse=True)  # one folder per Steam account
    if map_ts > 0:
        cutoff = map_ts + (2.0 if m else -5.0)
        for s in saves:
            if s.stat().st_mtime >= cutoff:
                return s.stem
    if m:
        name = m.group(1).strip()
        return name if any((SAVED / "SaveGames").glob(f"*/{name}.sav")) else None
    return None


def recent_agent_goal(port: int, game_time: float) -> str:
    role = "agent1" if port == 8090 else "agent2"
    prefixes = ((ROOT / "launcher-logs", f"{port}-*.log"),
                (A1 / "logs" / "overnight", f"{role}-*.log"))
    candidates = []
    for folder, pattern in prefixes:
        try:
            candidates += [(p.stat().st_mtime, p) for p in folder.glob(pattern)]
        except OSError:
            pass
    for stamp, path in sorted(candidates, reverse=True)[:3]:
        if time.time() - stamp > 12:
            continue
        try:
            with path.open("rb") as f:
                f.seek(max(0, f.seek(0, 2) - 16384))
                tail = f.read().decode("utf-8", errors="replace")
            reports = re.findall(r"^\[tick \d+\] t=([\d.]+).*?\btask=([^\r\n]+)", tail, re.M)
            if reports and abs(float(reports[-1][0]) - game_time) <= 8:
                return reports[-1][1][:78]
        except (OSError, ValueError):
            continue
    return "unknown (no fresh agent tick)"


def live_route(state: dict) -> str:
    p = state.get("pioneer") or {}
    mv = state.get("movement") or {}
    if not p.get("present"):
        return "Route: no playable pioneer"
    if state.get("autopilot_paused"):
        return "Route: paused"
    try:
        yaw = float((p.get("rotation") or {})["yaw"])
        if not math.isfinite(yaw):
            raise ValueError("invalid heading")
    except (KeyError, TypeError, ValueError):
        return f"Route: {mv.get('status', 'unknown')}"
    target = mv.get("target") if mv.get("has_target") else None
    loc = p.get("position") or {}
    if isinstance(target, dict):
        try:
            dx, dy = float(target["x"])-float(loc["x"]), float(target["y"])-float(loc["y"])
            if not math.isfinite(dx) or not math.isfinite(dy):
                raise ValueError("invalid target")
            target_yaw = math.degrees(math.atan2(dy, dx))
            turn = (target_yaw - yaw + 180) % 360 - 180
            turn_label = "straight ahead" if abs(turn) <= 8 else f"{abs(turn):.0f} deg {'right' if turn > 0 else 'left'}"
            return f"Route: {mv.get('status', '?')} | {math.hypot(dx, dy)/100:.0f} m {turn_label} | facing {yaw%360:.0f} deg"
        except (KeyError, TypeError, ValueError):
            pass
    return f"Route: {mv.get('status', '?')} | no active waypoint | facing {yaw%360:.0f} deg"


class Hud:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("Pioneer Command Center")
        self.root.attributes("-topmost", True)
        self.alpha_i = 0
        self.root.attributes("-alpha", ALPHAS[0])
        self.root.configure(bg=BG)
        self.root.geometry("+1960+20")
        self.status = tk.StringVar(value="Loading...")
        self.message = tk.StringVar(value="")
        self.board = tk.StringVar(value="")
        tk.Label(self.root, textvariable=self.status, justify="left", anchor="w", bg=BG, fg=FG,
                 font=("Consolas", 15)).pack(fill="x", padx=14, pady=(12, 6))
        grid = tk.Frame(self.root, bg=BG)
        grid.pack(fill="x", padx=14, pady=6)
        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)
        buttons = [
            # Ratings
            ("4 Best (+50)", lambda: self.rate(4), 0, 0, (4, 4)),
            ("3 Good (+25)", lambda: self.rate(3), 0, 1, (4, 4)),
            ("2 Neutral (0)", lambda: self.rate(2), 1, 0, (4, 4)),
            ("1 Bad / Final Warning (-50)", lambda: self.rate(1), 1, 1, (4, 4)),
            ("Leaderboard", self.leaderboard, 2, 0, (4, 4)),
            # Game & Agent Controls
            ("Respawn", self.respawn, 3, 0, (14, 4)),
            ("Spawn Buddy", self.spawn_buddy, 3, 1, (14, 4)),
            ("Restart Agents", self.restart_agents, 4, 0, (4, 4)),
            ("Restart From Load", self.restart_from_load, 4, 1, (4, 4)),
            # Utilities
            ("Save Snapshot", self.snapshot, 5, 0, (14, 4)),
            ("Opacity", self.cycle_opacity, 5, 1, (14, 4)),
            ("Close", self.root.destroy, 6, 0, (4, 4)),
        ]
        for label, fn, r, c, py in buttons:
            tk.Button(grid, text=label, padx=12, pady=8, command=lambda f=fn: self.run(f), width=17, bg=BTN, fg=FG,
                      activebackground="#3a4856", activeforeground=FG, relief="flat",
                      font=("Segoe UI", 19)).grid(row=r, column=c, padx=6, pady=py, sticky="ew")
        tk.Label(self.root, textvariable=self.message, justify="left", anchor="w", bg=BG, fg="#ffd27a",
                 wraplength=680, font=("Segoe UI", 16)).pack(fill="x", padx=14, pady=(8, 4))
        self.board_label = tk.Label(self.root, textvariable=self.board, justify="left", anchor="w", bg=BG, fg=FG,
                                    font=("Consolas", 20))
        self.board_label.pack(fill="x", padx=14, pady=(0, 12))
        self.root.update_idletasks()
        w = min(self.root.winfo_reqwidth(), 900)
        h = min(self.root.winfo_reqheight(), 980)
        x = max(1920, 3840 - w - 20)
        self.root.geometry(f"{w}x{h}+{x}+20")
        self.refresh()

    # run button work off the UI thread so the HUD never freezes
    def run(self, fn) -> None:
        threading.Thread(target=self.safe, args=(fn,), daemon=True).start()

    def safe(self, fn) -> None:
        try:
            fn()
        except Exception as e:
            self.say(f"Error: {e}")

    def say(self, text: str) -> None:
        self.root.after(0, self.message.set, text)

    def refresh(self) -> None:
        def work():
            lines = []
            for port, name in PORTS.items():
                h = api(port, "/api/health")
                if not h.get("ok"):
                    lines.append(f"{name} ({port}): offline")
                    continue
                s = api(port, "/api/state?peek=1")  # a plain read would swallow the agents' queued commands
                p = s.get("pioneer") or {}
                who = "in world" if p.get("present") else "no pioneer (menu?)"
                if p.get("present"):
                    who = "alive" if p.get("is_alive") else "dead"
                now = float(s.get("game_time_seconds") or 0)
                tag = "Main" if port == 8090 else "Chud"
                lines.append(f"{tag} ({port}): {who}, t={now:.0f}s")
                if p.get("present"):
                    lines.append("  Job: " + recent_agent_goal(port, now))
                    lines.append("  " + live_route(s))
            try:
                procs = agent_procs()
                a1 = any("8093" not in (p.get("CommandLine") or "") for p in procs)
                a2 = any("8093" in (p.get("CommandLine") or "") for p in procs)
                lines.append(f"Python agents: A1 {'running' if a1 else 'stopped'} | A2 {'running' if a2 else 'stopped'}")
                lines.append(f"Current load: {current_save_name() or 'unknown'}")
            except Exception:
                lines.append("Python agents: unknown")
            self.root.after(0, self.status.set, "\n".join(lines))
            self.root.after(3000, self.refresh)
        threading.Thread(target=work, daemon=True).start()

    def rate(self, n: int) -> None:
        names = {4: "Best +50", 3: "Good +25", 2: "Neutral 0", 1: "Bad / Final Warning -50"}
        # The mod has one command queue for both agents and the first reader takes it all, so each
        # agent gets its own copy in the log it already writes (read by SelfImprover.read_new_ratings).
        for agent in (A1, A2):
            with open(agent / "agent_state" / "run_lessons.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"sora_rating": n, "timestamp": datetime.now().isoformat(timespec="seconds")}) + "\n")
        cmds = [p.get("CommandLine") or "" for p in agent_procs()]
        off = [name for port, name in PORTS.items() if not any(str(port) in c for c in cmds)]
        self.say(f"{names[n]} sent to both agents." + (f" Not running, will miss it: {', '.join(off)}." if off else ""))

    def snapshot(self) -> None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        saved = []
        for src, tag in ((PROFILE, "agent1"), (A2 / "agent_state" / "learned_profile.json", "agent2")):
            if src.exists():
                dst_dir = src.parent / "profile_snapshots"
                dst_dir.mkdir(exist_ok=True)
                dst = dst_dir / f"learned_profile_{tag}_{stamp}.json"
                shutil.copy2(src, dst)
                saved.append(str(dst.relative_to(ROOT)))
        self.say("Snapshot saved: " + (", ".join(saved) if saved else "no learned_profile.json found"))

    def respawn(self) -> None:
        r = api(8090, "/api/respawn", {})
        self.say(f"Respawn: {r.get('message') or r.get('error') or json.dumps(r)[:120]}")

    def spawn_buddy(self) -> None:
        r = api(8090, "/api/buddy/spawn", {})
        self.say(f"Spawn Buddy: {r.get('message') or r.get('error') or json.dumps(r)[:120]}")

    def restart_agents(self) -> None:
        self.stop_agents()
        time.sleep(1)
        api(8090, "/api/autopilot", {"paused": False})
        self.start_agents()
        self.say("Restarted Agent 1 (8090) and Agent 2 (8093) in place on the current world.")

    def stop_agents(self) -> None:
        for p in agent_procs():
            subprocess.run(["taskkill", "/PID", str(p["ProcessId"]), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)

    def restart_from_load(self) -> None:
        save = current_save_name()
        if not save:  # never fall back to the mod's default "zero"
            self.say("Restart From Load: could not tell which save is loaded, so nothing was reloaded.")
            return
        self.say(f"Restart From Load: stopping agents and reloading '{save}'...")
        self.stop_agents()
        time.sleep(1)
        r = api(8090, "/api/load", {"save": save}, timeout=15)
        if not r.get("ok"):
            self.say(f"Reload of '{save}' failed: {r.get('reason') or r.get('error') or r.get('http_status')}. Restarting agents anyway.")
            self.start_agents()
            return
        deadline = time.time() + 90
        time.sleep(8)  # let the old world tear down before polling
        ready = False
        while time.time() < deadline:
            h = api(8090, "/api/health")
            if h.get("ok") and (h.get("data") or {}).get("pioneer_present"):
                ready = True
                break
            time.sleep(2)
        time.sleep(3)
        b = api(8090, "/api/buddy/spawn", {}, timeout=10)
        api(8090, "/api/autopilot", {"paused": False})
        self.start_agents()
        self.say(f"Restart From Load '{save}': world {'back' if ready else 'not confirmed'}, "
                 f"buddy {'spawned' if b.get('ok') else 'spawn not confirmed'}, both agents restarted.")

    def start_agents(self) -> None:
        # The watchdog may have restarted them already; never run two agents on one port.
        cmds = " ".join(p.get("CommandLine") or "" for p in agent_procs())
        if ":8090" not in cmds:
            subprocess.Popen([str(PY), "-u", "-m", "agent.main", "--url", "http://127.0.0.1:8090"], cwd=str(A1),
                             stdout=open(ROOT / "agent-v21-live.log", "a"), stderr=open(ROOT / "agent-v21-err.log", "a"),
                             creationflags=NO_WINDOW)
        if ":8093" not in cmds:
            subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(A2 / "run_agent2.ps1")],
                             cwd=str(A2), creationflags=NO_WINDOW)

    def leaderboard(self) -> None:
        if self.board.get():  # second click hides it
            self.board.set("")
            return
        if not LEADERBOARD.exists():
            self.board.set("Leaderboard: no finished run logged yet.\n+1/s survive, +0.5/item, +150 pod,\n+25 kill, +20 structure, -5 wall bump")
            return
        runs = []
        for line in LEADERBOARD.read_text(encoding="utf-8").splitlines():
            try:
                runs.append(json.loads(line))
            except ValueError:
                pass
        if not runs:
            self.board.set("Leaderboard: no finished run logged yet.")
            return
        runs.sort(key=lambda r: float(r.get("total_score", 0) or 0), reverse=True)
        rows = [f"{i}. {float(r.get('total_score', 0) or 0):8.1f}  {r.get('run_id', '')}  {r.get('save_name', '')}"
                for i, r in enumerate(runs[:5], 1)]
        self.board.set("Leaderboard (top 5)\n" + "\n".join(rows))

    def cycle_opacity(self) -> None:
        self.alpha_i = (self.alpha_i + 1) % len(ALPHAS)
        a = ALPHAS[self.alpha_i]
        self.root.attributes("-alpha", a)
        self.say(f"Opacity {a:.2f}")


if __name__ == "__main__":
    Hud().root.mainloop()
