"""Agent-callable command line for Pioneer Autopilot.

Any external agent (voice, chat, or another controller) can run this locally to
drive the Satisfactory pioneer through the mod's local HTTP API on 127.0.0.1:8090.

    python -m agent.cli status
    python -m agent.cli cmd "mine 20 iron"
    python -m agent.cli pause | resume | stop
    python -m agent.cli state [--peek]

Every invocation prints exactly one JSON object to stdout and exits with:
    0  success
    1  the mod answered with an error (ok false or HTTP >= 400)
    2  bad usage
    3  the mod API could not be reached (game not running, mod not loaded, wrong port)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Sequence

import httpx

from . import __version__

DEFAULT_URL = "http://127.0.0.1:8090"
DEFAULT_SENDER = "agent-cli"

EXIT_OK = 0
EXIT_API_ERROR = 1
EXIT_USAGE = 2
EXIT_UNREACHABLE = 3

COMMANDS = ("status", "cmd", "pause", "resume", "stop", "state", "plan-factory", "build-factory", "help")


class CliUsageError(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise CliUsageError(message)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m agent.cli",
        description="Command Pioneer Autopilot (Satisfactory) through its local HTTP API. Prints one JSON object.",
    )
    parser.add_argument("--url", default=os.environ.get("PIONEER_API_URL", DEFAULT_URL),
                        help=f"mod API base URL (default {DEFAULT_URL}, env PIONEER_API_URL)")
    parser.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout in seconds (default 10)")
    parser.add_argument("--sender", default=os.environ.get("PIONEER_AGENT_NAME", DEFAULT_SENDER),
                        help="name recorded with queued commands (env PIONEER_AGENT_NAME)")
    parser.add_argument("--compact", action="store_true", help="print single-line JSON")
    sub = parser.add_subparsers(dest="command", metavar="{" + ",".join(COMMANDS) + "}")

    sub.add_parser("status", help="is the mod reachable, is a world loaded, is the autopilot paused (GET /api/health)")
    p_cmd = sub.add_parser("cmd", help="queue a command as if typed in chat, e.g. cmd \"mine 20 iron\" (POST /api/command)")
    p_cmd.add_argument("text", nargs="+", help="command text; a leading /ai is optional")
    sub.add_parser("pause", help="pause the autopilot (POST /api/autopilot pause)")
    sub.add_parser("resume", help="resume the autopilot (POST /api/autopilot resume)")
    sub.add_parser("stop", help="cancel movement and pause the autopilot (POST /api/autopilot stop)")
    p_state = sub.add_parser("state", help="full world snapshot (GET /api/state)")
    p_state.add_argument("--peek", action="store_true",
                         help="do not consume unread /ai chat commands, so the running planner still receives them")
    p_plan = sub.add_parser("plan-factory", help="design a logical factory blueprint (works offline or with live mod)")
    p_plan.add_argument("target", nargs="+", help="target item (e.g. Iron Plate, Reinforced Iron Plate, Coal Power)")
    p_plan.add_argument("--rate", type=float, default=None, help="target items/min (or MW for Coal Power)")
    p_plan.add_argument("--belt-tier", type=int, default=2, help="max conveyor belt tier 1..6 (default 2)")
    p_plan.add_argument("--miner-tier", type=int, default=1, help="miner tier 1..3 (default 1)")
    p_plan.add_argument("--purity", default="normal", choices=["impure", "normal", "pure"], help="node purity")
    p_plan.add_argument("--pole-tier", type=int, default=1, help="power pole tier 1..3 (default 1)")
    p_plan.add_argument("--offline", action="store_true", help="plan offline using baseline Satisfactory 1.2 catalog")

    p_build = sub.add_parser("build-factory", help="design and autonomously construct a factory via the mod API")
    p_build.add_argument("target", nargs="+", help="target item (e.g. Iron Plate, Rotor, Coal Power)")
    p_build.add_argument("--rate", type=float, default=None, help="target items/min (or MW for Coal Power)")
    p_build.add_argument("--belt-tier", type=int, default=2, help="max conveyor belt tier 1..6 (default 2)")
    p_build.add_argument("--miner-tier", type=int, default=1, help="miner tier 1..3 (default 1)")
    p_build.add_argument("--purity", default="normal", choices=["impure", "normal", "pure"], help="node purity")
    p_build.add_argument("--pole-tier", type=int, default=1, help="power pole tier 1..3 (default 1)")
    p_build.add_argument("--skip-material-check", action="store_true", help="skip pre-flight material check")

    sub.add_parser("help", help="list commands as JSON")
    return parser


def _emit(payload: dict[str, Any], compact: bool) -> None:
    text = json.dumps(payload, separators=(",", ":")) if compact else json.dumps(payload, indent=2)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _request(url: str, timeout: float, method: str, path: str,
             body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    with httpx.Client(base_url=url.rstrip("/"), timeout=timeout) as http:
        resp = http.request(method, path, json=body)
    try:
        data = resp.json()
    except ValueError:
        data = {"ok": False, "error": resp.text[:500] or f"HTTP {resp.status_code}"}
    if not isinstance(data, dict):
        data = {"ok": False, "error": "unexpected non-object JSON response", "raw": data}
    return resp.status_code, data


def _help_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "cli": "python -m agent.cli",
        "cli_version": __version__,
        "default_url": DEFAULT_URL,
        "commands": {
            "status": "GET /api/health",
            "cmd <text>": "POST /api/command {\"command\": text, \"sender\": sender}",
            "pause": "POST /api/autopilot {\"action\": \"pause\"}",
            "resume": "POST /api/autopilot {\"action\": \"resume\"}",
            "stop": "POST /api/autopilot {\"action\": \"stop\"}",
            "state [--peek]": "GET /api/state (peek keeps unread /ai commands queued)",
            "plan-factory <item> [--rate N]": "design a production plan & 3D facility blueprint",
            "build-factory <item> [--rate N]": "design and autonomously build a factory via /api/build/*",
        },
        "exit_codes": {"0": "success", "1": "mod returned an error", "2": "bad usage", "3": "mod API unreachable"},
        "protocol": "AGENT_PROTOCOL.md",
    }


def run(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if not args.command:
            raise CliUsageError("missing command; use one of: " + ", ".join(COMMANDS))
    except CliUsageError as exc:
        _emit({"ok": False, "error": str(exc), "usage": parser.format_usage().strip()}, compact=False)
        return EXIT_USAGE

    name = args.command
    if name == "help":
        _emit(_help_payload(), args.compact)
        return EXIT_OK

    if name in ("plan-factory", "build-factory"):
        from agent.build_executor import FactoryBuildExecutor
        from agent.client import ModApiError, PioneerClient
        from agent.factory_planner import RecipeCatalog, plan_factory
        from agent.layout_engine import design_facility, validate_blueprint

        target = " ".join(args.target).strip()
        base = {"command": name, "url": args.url.rstrip("/"), "target": target}
        catalog = RecipeCatalog()
        nodes: list[dict[str, Any]] = []
        existing: list[dict[str, Any]] = []

        if name == "plan-factory" and args.offline:
            pass
        else:
            try:
                with PioneerClient(args.url, timeout=args.timeout) as client:
                    rec_resp = client.get_recipes()
                    if rec_resp.get("ok"):
                        catalog = RecipeCatalog.from_api(rec_resp.get("data") or {})
                    nodes_resp = client.get_world_nodes(unoccupied_only=True)
                    if nodes_resp.get("ok"):
                        nodes = (nodes_resp.get("data") or {}).get("nodes", [])
                    layout_resp = client.get_factory_layout()
                    if layout_resp.get("ok"):
                        existing = (layout_resp.get("data") or {}).get("buildables", [])
            except ModApiError as exc:
                if name == "build-factory":
                    _emit({**base, "ok": False, "reachable": False, "error": str(exc)}, args.compact)
                    return EXIT_UNREACHABLE

        try:
            plan = plan_factory(
                target,
                args.rate,
                max_belt_tier=args.belt_tier,
                miner_tier=args.miner_tier,
                node_purity=args.purity,
                catalog=catalog,
            )
        except ValueError as exc:
            _emit({**base, "ok": False, "error": str(exc)}, args.compact)
            return EXIT_USAGE

        bp = design_facility(plan, world_nodes=nodes, existing_buildables=existing, pole_tier=args.pole_tier)
        geo_errors = validate_blueprint(bp)

        if name == "plan-factory":
            _emit({**base, "ok": not geo_errors, "validation_errors": geo_errors, "blueprint": bp.to_dict()}, args.compact)
            return EXIT_OK if not geo_errors else EXIT_API_ERROR

        try:
            with PioneerClient(args.url, timeout=args.timeout) as client:
                executor = FactoryBuildExecutor(
                    client,
                    check_materials_before_build=not args.skip_material_check,
                )
                result = executor.execute(bp)
        except ModApiError as exc:
            _emit({**base, "ok": False, "reachable": False, "error": str(exc)}, args.compact)
            return EXIT_UNREACHABLE

        ok = result.status == "completed"
        _emit({**base, "ok": ok, "result": result.to_dict(), "blueprint_counts": bp.to_dict()["counts"]}, args.compact)
        return EXIT_OK if ok else EXIT_API_ERROR

    if name == "status":
        method, path, body = "GET", "/api/health", None
    elif name == "state":
        method, path, body = "GET", "/api/state" + ("?peek=1" if args.peek else ""), None
    elif name == "cmd":
        text = " ".join(args.text).strip()
        if not text:
            _emit({"ok": False, "command": name, "error": "empty command text"}, args.compact)
            return EXIT_USAGE
        method, path, body = "POST", "/api/command", {"command": text, "sender": args.sender}
    else:  # pause, resume, stop
        method, path, body = "POST", "/api/autopilot", {"action": name}

    base = {"command": name, "url": args.url.rstrip("/")}
    try:
        status, data = _request(args.url, args.timeout, method, path, body)
    except httpx.HTTPError as exc:
        _emit({**base, "ok": False, "reachable": False,
               "error": f"Pioneer Autopilot API not reachable at {args.url}: {exc.__class__.__name__}: {exc}"},
              args.compact)
        return EXIT_UNREACHABLE

    ok = status < 400 and data.get("ok", True) is not False
    out: dict[str, Any] = {**base, "ok": ok, "http_status": status}
    if name == "state":
        out["peek"] = bool(args.peek)
    if name == "cmd":
        out["queued"] = body["command"] if body else None
    out["response"] = data
    if not ok and "error" in data:
        out["error"] = data["error"]
    _emit(out, args.compact)
    return EXIT_OK if ok else EXIT_API_ERROR


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
