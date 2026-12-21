"""Tests for PioneerClient.respawn() and should_auto_respawn()."""

import json

import httpx

from agent.client import PioneerClient, reset_auto_respawn_cooldown, should_auto_respawn


def make_client(handler):
    client = PioneerClient("http://127.0.0.1:8090")
    client._http = httpx.Client(base_url="http://127.0.0.1:8090", transport=httpx.MockTransport(handler))
    return client


def test_respawn_posts_to_api_respawn_without_force():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content or b"{}")
        return httpx.Response(200, json={"ok": True, "was_dead": True, "triggered": True,
                                         "method": "AFGPlayerController::StartRespawn"})

    resp = make_client(handler).respawn()
    assert seen == {"method": "POST", "path": "/api/respawn", "body": {"force": False}}
    assert resp["ok"] is True and resp["was_dead"] is True and resp["triggered"] is True
    assert resp["method"] == "AFGPlayerController::StartRespawn"


def test_respawn_force_flag():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content or b"{}")
        return httpx.Response(200, json={"ok": True, "was_dead": False, "triggered": True, "forced": True})

    resp = make_client(handler).respawn(force=True)
    assert seen["body"] == {"force": True}
    assert resp["forced"] is True


def test_respawn_not_dead_refusal_is_returned():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"ok": False, "was_dead": False, "triggered": False,
                                         "reason": "pioneer_not_dead"})

    resp = make_client(handler).respawn()
    assert resp["ok"] is False
    assert resp["reason"] == "pioneer_not_dead"
    assert resp["status_code"] == 409


def test_should_auto_respawn_on_is_dead():
    reset_auto_respawn_cooldown()
    assert should_auto_respawn({"pioneer": {"is_dead": True, "health": 0}}, now=100.0) is True


def test_should_auto_respawn_on_zero_health_and_not_alive():
    reset_auto_respawn_cooldown()
    assert should_auto_respawn({"pioneer": {"health": 0}}, now=100.0) is True
    reset_auto_respawn_cooldown()
    assert should_auto_respawn({"pioneer": {"is_alive": False, "health": 30}}, now=100.0) is True


def test_should_not_respawn_when_alive():
    reset_auto_respawn_cooldown()
    assert should_auto_respawn({"pioneer": {"is_dead": False, "is_alive": True, "health": 31}}, now=100.0) is False
    assert should_auto_respawn({}, now=100.0) is False


def test_cooldown_prevents_spam():
    reset_auto_respawn_cooldown()
    dead = {"pioneer": {"is_dead": True, "health": 0}}
    assert should_auto_respawn(dead, cooldown=15.0, now=100.0) is True
    assert should_auto_respawn(dead, cooldown=15.0, now=101.0) is False
    assert should_auto_respawn(dead, cooldown=15.0, now=114.9) is False
    assert should_auto_respawn(dead, cooldown=15.0, now=115.0) is True


def test_stuck_in_lethal_hazard_triggers():
    reset_auto_respawn_cooldown()
    alive = {"pioneer": {"is_dead": False, "health": 5}}
    assert should_auto_respawn(alive, now=200.0, stuck_in_lethal_hazard=True) is True
    assert should_auto_respawn(alive, now=201.0, stuck_in_lethal_hazard=True) is False
