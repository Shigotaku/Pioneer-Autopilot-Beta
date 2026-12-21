"""Hard cheat lock: cheat/console/transfer attempts raise PermissionError and print [CHEAT BLOCKED]."""

from __future__ import annotations

import httpx
import pytest

from agent import client as client_mod
from agent.client import PioneerClient

CHEAT_PATHS = ["/api/console", "/api/cheat", "/api/give", "/api/teleport", "/api/unlock",
               "/api/transfer", "/api/buddy/give", "/api/buddy/transfer", "/api/inventory/transfer", "/api/inventory/add"]
CONSOLE_KEYS = ["~", "\u0060", "tilde", "Tilde", "backquote", "grave", "oem_3", "VK_OEM_3"]
CHEAT_COMMANDS = ["/cheat", "/give", "/additem", "/fly", "/god", "/nocost", "/nopower",
                  "/teleport", "/tp", "/unlock", "/console", "/exec"]
BUDDY_HOST_ROUTES = ["/api/physical/interact", "/api/physical/craft", "/api/action/craft", "/api/physical/build",
                     "/api/action/build", "/api/build/place", "/api/build/recipe", "/api/physical/dismantle",
                     "/api/action/dismantle", "/api/physical/conveyor", "/api/build/conveyor", "/api/physical/wire",
                     "/api/build/wire", "/api/physical/hub", "/api/action/milestone"]


@pytest.fixture
def sent(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_request(self, method, path, json=None, params=None):
        calls.append((method, path))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request(method, "http://127.0.0.1" + path))

    monkeypatch.setattr(httpx.Client, "request", fake_request)
    return calls


def blocked(fn, capsys, sent):
    with pytest.raises(PermissionError, match="CHEAT_ACCESS_DISABLED"):
        fn()
    assert "[CHEAT BLOCKED]" in capsys.readouterr().err
    assert sent == []


@pytest.mark.parametrize("port", [8090, 8093])
@pytest.mark.parametrize("path", CHEAT_PATHS)
def test_cheat_endpoints_hard_error(sent, capsys, port, path):
    c = PioneerClient(f"http://127.0.0.1:{port}")
    blocked(lambda: c._request("POST", path, {}), capsys, sent)


@pytest.mark.parametrize("key", CONSOLE_KEYS)
def test_console_opener_keys_hard_error(sent, capsys, key):
    c = PioneerClient("http://127.0.0.1:8090")
    blocked(lambda: c._request("POST", "/api/input/key", {"key": key, "action": "tap"}), capsys, sent)


@pytest.mark.parametrize("cmd", CHEAT_COMMANDS)
@pytest.mark.parametrize("route,field", [("/api/chat", "message"), ("/api/command", "command")])
def test_cheat_slash_commands_hard_error(sent, capsys, cmd, route, field):
    c = PioneerClient("http://127.0.0.1:8090")
    blocked(lambda: c._request("POST", route, {field: f"{cmd.upper()} iron 10"}), capsys, sent)
    blocked(lambda: c._request("POST", route, {field: f"/ai {cmd} iron"}), capsys, sent)


@pytest.mark.parametrize("path", BUDDY_HOST_ROUTES)
def test_buddy_cannot_write_main_pioneer(sent, capsys, path):
    buddy = PioneerClient("http://127.0.0.1:8093")
    blocked(lambda: buddy._request("POST", path, {}), capsys, sent)
    main = PioneerClient("http://127.0.0.1:8090")
    assert main._request("POST", path, {})["ok"] is True


def test_normal_keys_chat_routes_still_work(sent):
    c = PioneerClient("http://127.0.0.1:8090")
    assert c._request("POST", "/api/input/key", {"key": "E", "action": "tap"})["ok"] is True
    assert c._request("POST", "/api/input/key", {"key": "LeftMouseButton", "action": "tap"})["ok"] is True
    assert c.chat("hello pioneer")["ok"] is True
    assert c.chat("/ai status")["ok"] is True
    assert c.send_command("mine 20 iron")["ok"] is True
    assert c.send_command("/ai tpx is not /tp")["ok"] is True
    assert c.health()["ok"] is True
    assert c.get_state()["ok"] is True
    assert len(sent) == 8


def test_buddy_attack_key_still_rerouted(sent):
    buddy = PioneerClient("http://127.0.0.1:8093")
    assert buddy._request("POST", "/api/input/key", {"key": "LeftMouseButton", "action": "tap"})["ok"] is True
    assert sent == [("POST", "/api/buddy/attack")]


def test_guard_helpers_exist():
    assert "/api/console" in client_mod._CHEAT_PATHS
