"""Tests for the agent-callable CLI (agent.cli) against the mock mod server."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from agent import cli
from agent.mock_server import MockServer

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def server():
    srv = MockServer(port=0).start()
    yield srv
    srv.stop()


def run_cli(capsys, server, *args):
    code = cli.run(["--url", server.url, *args])
    out = capsys.readouterr().out
    return code, json.loads(out)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_status(capsys, server):
    code, out = run_cli(capsys, server, "status")
    assert code == 0
    assert out["ok"] is True and out["command"] == "status" and out["http_status"] == 200
    assert out["response"]["data"]["world_loaded"] is True
    assert out["response"]["data"]["autopilot_paused"] is False


def test_pause_resume_stop(capsys, server):
    code, out = run_cli(capsys, server, "pause")
    assert code == 0 and out["response"]["data"]["autopilot_paused"] is True
    assert server.world.paused is True

    code, out = run_cli(capsys, server, "status")
    assert out["response"]["data"]["autopilot_paused"] is True

    code, out = run_cli(capsys, server, "resume")
    assert code == 0 and out["response"]["data"]["autopilot_paused"] is False
    assert server.world.paused is False

    server.world.move_target = {"x": 1000.0, "y": 0.0, "z": 0.0}
    code, out = run_cli(capsys, server, "stop")
    assert code == 0 and out["response"]["data"]["autopilot_paused"] is True
    assert server.world.paused is True and server.world.move_target is None


def test_cmd_queues_command_for_planner(capsys, server):
    code, out = run_cli(capsys, server, "--sender", "grocky", "cmd", "mine", "20", "iron")
    assert code == 0 and out["queued"] == "mine 20 iron"
    assert out["response"]["message"] == "Command queued"
    cmds = server.world.commands
    assert len(cmds) == 1 and cmds[0]["text"] == "mine 20 iron" and cmds[0]["sender"] == "grocky"


def test_cmd_strips_ai_prefix_like_chat(capsys, server):
    code, out = run_cli(capsys, server, "cmd", "/ai", "craft", "5", "iron", "plates")
    assert code == 0
    assert server.world.commands[0]["text"] == "craft 5 iron plates"


def test_state_drains_commands_but_peek_does_not(capsys, server):
    run_cli(capsys, server, "cmd", "mine 3 limestone")

    code, out = run_cli(capsys, server, "state", "--peek")
    assert code == 0 and out["peek"] is True
    state = out["response"]
    assert state["pioneer"]["present"] is True
    assert [c["text"] for c in state["commands"]] == ["mine 3 limestone"]

    code, out = run_cli(capsys, server, "state", "--peek")
    assert [c["text"] for c in out["response"]["commands"]] == ["mine 3 limestone"]

    code, out = run_cli(capsys, server, "state")
    assert out["peek"] is False
    assert [c["text"] for c in out["response"]["commands"]] == ["mine 3 limestone"]

    code, out = run_cli(capsys, server, "state")
    assert out["response"]["commands"] == []


def test_compact_is_single_line_json(capsys, server):
    code = cli.run(["--url", server.url, "--compact", "status"])
    out = capsys.readouterr().out
    assert code == 0 and out.count("\n") == 1
    assert json.loads(out)["ok"] is True


def test_unreachable_returns_json_and_exit_3(capsys):
    url = f"http://127.0.0.1:{free_port()}"
    code = cli.run(["--url", url, "--timeout", "2", "status"])
    out = json.loads(capsys.readouterr().out)
    assert code == cli.EXIT_UNREACHABLE == 3
    assert out["ok"] is False and out["reachable"] is False
    assert "not reachable" in out["error"]


@pytest.mark.parametrize("args", [[], ["fly"], ["cmd"], ["status", "--bogus"]])
def test_usage_errors_return_json_and_exit_2(capsys, args):
    code = cli.run(args)
    out = json.loads(capsys.readouterr().out)
    assert code == cli.EXIT_USAGE == 2
    assert out["ok"] is False and "usage" in out


def test_help_lists_commands(capsys):
    code = cli.run(["help"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    for name in ("status", "cmd <text>", "pause", "resume", "stop", "state [--peek]"):
        assert name in out["commands"]


def test_module_entry_point_exit_code(server):
    proc = subprocess.run(
        [sys.executable, "-m", "agent.cli", "--url", server.url, "--compact", "pause"],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["response"]["data"]["autopilot_paused"] is True

    proc = subprocess.run(
        [sys.executable, "-m", "agent.cli", "--url", f"http://127.0.0.1:{free_port()}", "--timeout", "2", "state"],
        cwd=ROOT, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 3
    assert json.loads(proc.stdout)["ok"] is False
