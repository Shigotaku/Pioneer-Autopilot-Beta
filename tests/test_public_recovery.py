"""The public planner does not load a save or send inputs on death."""

from types import SimpleNamespace

from agent.planner import Planner


def test_dead_pioneer_waits_for_player_input():
    state = {"ok": True, "pioneer": {"is_dead": True, "health": 0}}
    planner = object.__new__(Planner)
    planner.client = SimpleNamespace(get_state=lambda: state)
    assert planner.step() is state
