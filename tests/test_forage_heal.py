"""Unit tests for agent.forage_heal (physical berry foraging / eating)."""

import math
import copy

import pytest

from agent import forage_heal as fh


def make_state(hp=40.0, inv=None, pos=(0.0, 0.0, 0.0), **extra):
    inv = inv if inv is not None else []
    st = {
        "pioneer": {
            "present": True,
            "health": hp,
            "max_health": 100.0,
            "position": {"x": pos[0], "y": pos[1], "z": pos[2]},
            "inventory": [{"item": n, "class": c, "amount": a} for n, c, a in inv],
        },
        "movement": {"status": "moving", "has_target": True},
        "last_pickup": None,
    }
    st.update(extra)
    return st


class FakeClient:
    """Simulates the mod: keys, optional equip hook, eating on Left Click when item in hand."""

    def __init__(self, state, equip_hook=False, hand_cycle=None, eat_works=True):
        self.state = copy.deepcopy(state)
        self.equip_hook = equip_hook
        self.hand_cycle = list(hand_cycle or [])
        self.cycle_idx = 0
        self.eat_works = eat_works
        self.calls = []
        self.hand = None
        self.moves = []

    def _count(self, item):
        return fh.healing_inventory(self.state).get(item, 0)

    def _set_count(self, item, n):
        inv = self.state["pioneer"]["inventory"]
        for s in inv:
            if fh.canonical_item(s["item"]) == item:
                s["amount"] = n
                return
        inv.append({"item": item, "class": "", "amount": n})

    def get_state(self, peek=False):
        st = copy.deepcopy(self.state)
        if self.hand is not None:
            st["pioneer"]["hand_item"] = self.hand
        return st

    def move(self, x, y, z, acceptance_radius=200.0):
        self.moves.append((x, y, z))
        self.state["pioneer"]["position"] = {"x": x, "y": y, "z": z}
        return {"ok": True}

    def look(self, x=None, y=None, z=None, **kw):
        return {"ok": True}

    def _request(self, method, path, json=None, params=None):
        self.calls.append((method, path, json))
        if path in fh.EQUIP_HAND_PATHS:
            if not self.equip_hook:
                return {"ok": False, "status_code": 404, "error": "not found"}
            self.hand = json["item"]
            return {"ok": True}
        if path == "/api/input/key":
            key = json["key"]
            if key in ("MouseScrollUp", "MouseScrollDown") and self.hand_cycle:
                self.cycle_idx = (self.cycle_idx + 1) % len(self.hand_cycle)
                self.hand = self.hand_cycle[self.cycle_idx]
            if key == "LeftMouseButton" and self.eat_works:
                item = fh.canonical_item(self.hand)
                if item and self._count(item) > 0:
                    self._set_count(item, self._count(item) - 1)
                    p = self.state["pioneer"]
                    p["health"] = min(p["max_health"], p["health"] + fh.HEAL_VALUES[item])
            if key == "E" and getattr(self, "bush_item", None):
                self._set_count(self.bush_item, self._count(self.bush_item) + 1)
            return {"ok": True}
        if path == "/api/physical/interact":
            return {"ok": True}
        return {"ok": False, "status_code": 404}

    def keys(self):
        return [c[2]["key"] for c in self.calls if c[1] == "/api/input/key"]


def healer(client):
    return fh.ForageHealer(client, sleep=lambda s: None, eat_animation_s=0.0, verify_timeout_s=0.0)


# ------------------------------------------------------------ recognition

@pytest.mark.parametrize("name,expected", [
    ("Paleberry", "Paleberry"), ("Desc_Berry", "Paleberry"), ("Desc_Berry_C", "Paleberry"),
    ("Beryl Nut", "Beryl Nut"), ("Desc_Nut", "Beryl Nut"),
    ("Bacon Agaric", "Bacon Agaric"), ("Desc_Shroom", "Bacon Agaric"),
    ("Medicinal Inhaler", "Medicinal Inhaler"),
    ("Leaves", None), ("Iron Ore", None), (None, None),
])
def test_canonical_item(name, expected):
    assert fh.canonical_item(name) == expected


def test_heal_values():
    assert fh.HEAL_VALUES["Paleberry"] == 10.0
    assert fh.HEAL_VALUES["Beryl Nut"] == 5.0
    assert fh.HEAL_VALUES["Bacon Agaric"] == 20.0


def test_healing_inventory_counts_by_name_or_class():
    st = make_state(inv=[("Beryl Nut", "Desc_Nut", 5), ("Something", "Desc_Berry", 2),
                         ("Leaves", "Desc_Leaves", 8)])
    assert fh.healing_inventory(st) == {"Beryl Nut": 5, "Paleberry": 2}


# ------------------------------------------------------------ should_heal

def test_should_heal_thresholds():
    assert not fh.should_heal(make_state(hp=90))
    assert not fh.should_heal(make_state(hp=70))
    assert fh.should_heal(make_state(hp=69))
    assert fh.should_heal(make_state(hp=38.7))


def test_should_heal_false_when_dead():
    assert not fh.should_heal(make_state(hp=0))
    st = make_state(hp=30)
    st["pioneer"]["present"] = False
    assert not fh.should_heal(st)


# ------------------------------------------------------------ choosing items

def test_emergency_eats_biggest_first():
    eats = fh.choose_eats({"Beryl Nut": 3, "Bacon Agaric": 1, "Paleberry": 1}, 30, 100, 100, emergency=True)
    assert eats[0] == "Bacon Agaric"
    assert eats[1] == "Paleberry"


def test_non_emergency_prefers_small_items():
    eats = fh.choose_eats({"Beryl Nut": 2, "Bacon Agaric": 2}, 60, 70, 100, emergency=False)
    assert eats == ["Beryl Nut", "Beryl Nut"]


def test_choose_eats_stops_at_goal_and_inventory():
    assert fh.choose_eats({"Paleberry": 10}, 65, 70, 100, emergency=False) == ["Paleberry"]
    assert fh.choose_eats({"Beryl Nut": 1}, 20, 100, 100, emergency=True) == ["Beryl Nut"]
    assert fh.choose_eats({}, 20, 100, 100, emergency=True) == []


def test_inhaler_saved_when_small_items_exist():
    eats = fh.choose_eats({"Medicinal Inhaler": 1, "Paleberry": 1}, 60, 70, 100, emergency=False)
    assert eats == ["Paleberry"]


# ------------------------------------------------------------ planning

def test_plan_eat_live_case_beryl_nuts():
    st = make_state(hp=38.7, inv=[("Beryl Nut", "Desc_Nut", 5), ("Leaves", "Desc_Leaves", 8)])
    plan = fh.plan_heal_or_forage(st)
    assert plan.action == "eat"
    assert plan.emergency
    assert plan.eats == ["Beryl Nut"] * 5
    assert plan.goal_hp == 100.0  # out of danger -> full


def test_plan_in_danger_targets_safe_hp():
    st = make_state(hp=40, inv=[("Paleberry", "Desc_Berry", 10)])
    plan = fh.plan_heal_or_forage(st, {"retreating": True})
    assert plan.in_danger
    assert plan.goal_hp == 70.0
    assert len(plan.eats) == 3  # 40 -> 50 -> 60 -> 70


def test_plan_none_when_healthy():
    plan = fh.plan_heal_or_forage(make_state(hp=95, inv=[("Paleberry", "Desc_Berry", 3)]))
    assert plan.action == "none"


def test_plan_forage_when_no_items_and_bush_exposed():
    st = make_state(hp=35, inv=[("Leaves", "Desc_Leaves", 3)],
                    nearby_forage=[{"id": "bush1", "item": "Paleberry", "position": {"x": 2000, "y": 0, "z": 0}}])
    plan = fh.plan_heal_or_forage(st)
    assert plan.action == "forage"
    assert plan.forage_target.id == "bush1"


def test_plan_no_healing_available_without_forage_data():
    plan = fh.plan_heal_or_forage(make_state(hp=35))
    assert plan.action == "no_healing_available"


def test_forage_avoids_danger_zones_and_picks_next_nearest():
    st = make_state(hp=30, nearby_forage=[
        {"id": "near_danger", "class": "Desc_Nut", "position": {"x": 1000, "y": 0, "z": 0}},
        {"id": "safe", "item": "Bacon Agaric", "position": {"x": 0, "y": 5000, "z": 0}},
        {"id": "leaves", "item": "Leaves", "position": {"x": 100, "y": 0, "z": 0}},
    ])
    target = fh.select_forage_target(st, danger_zones=[{"x": 1200, "y": 0, "radius": 1500}])
    assert target is not None and target.id == "safe"
    assert target.item == "Bacon Agaric"


def test_forage_uses_known_bushes_and_ignores_far_ones():
    st = make_state(hp=30)
    known = [{"id": "far", "item": "Paleberry", "x": 90000, "y": 0, "z": 0},
             {"id": "k1", "item": "Paleberry", "x": 3000, "y": 0, "z": 0}]
    t = fh.select_forage_target(st, known_bushes=known)
    assert t is not None and t.id == "k1"


def test_forage_avoids_nearby_hostile():
    st = make_state(hp=30,
                    nearby_forage=[{"id": "b", "item": "Paleberry", "position": {"x": 1000, "y": 0, "z": 0}}],
                    nearby_creatures=[{"id": "hog", "position": {"x": 1500, "y": 0, "z": 0}, "distance": 1500}])
    assert fh.select_forage_target(st) is None


def test_plan_to_dict_serializable():
    d = fh.plan_heal_or_forage(make_state(hp=35)).to_dict()
    assert d["action"] == "no_healing_available" and d["forage_target"] is None


# ------------------------------------------------------------ physical eating

def test_eat_refuses_click_when_hand_cannot_be_confirmed():
    st = make_state(hp=38.7, inv=[("Beryl Nut", "Desc_Nut", 5)])
    c = FakeClient(st, equip_hook=False)
    rep = healer(c).execute_physical_eat(st)
    assert not rep["ok"]
    assert "LeftMouseButton" not in c.keys()
    assert "equip_hand" in rep["reason"]
    assert c.state["pioneer"]["health"] == 38.7


def test_eat_with_equip_hook_eats_until_goal():
    st = make_state(hp=38.7, inv=[("Beryl Nut", "Desc_Nut", 5)])
    c = FakeClient(st, equip_hook=True)
    rep = healer(c).execute_physical_eat(st)
    assert rep["ok"]
    assert rep["eaten"] == ["Beryl Nut"] * 5
    assert rep["hp_after"] == pytest.approx(63.7)
    assert c.keys().count("LeftMouseButton") == 5
    assert rep["hand_after"] == "holstered"
    assert c.keys()[-1] == "H"


def test_eat_in_danger_re_equips_zapper_and_stops_at_safe():
    st = make_state(hp=40, inv=[("Paleberry", "Desc_Berry", 10)])
    c = FakeClient(st, equip_hook=True)
    rep = healer(c).execute_physical_eat(st, {"in_combat": True})
    assert rep["eaten"] == ["Paleberry"] * 3
    assert rep["hp_after"] == pytest.approx(70.0)
    assert rep["hand_after"] == "xeno_zapper"
    assert "1" not in c.keys()  # 1-0 are Build Gun hotbar keys; the zapper comes back via equip_hand
    assert any(path in ("/api/physical/equip_hand", "/api/physical/equip_hand_item")
               and (js or {}).get("item") == "Xeno-Zapper" for _, path, js in c.calls)


def test_eat_when_item_already_in_hand_needs_no_hook():
    st = make_state(hp=45, inv=[("Paleberry", "Desc_Berry", 2)])
    c = FakeClient(st, equip_hook=False)
    c.hand = "Paleberry"
    st["pioneer"]["hand_item"] = "Paleberry"
    rep = healer(c).execute_physical_eat(st)
    assert rep["ok"] and rep["attempts"][0]["equip"] == "already_in_hand"


def test_eat_scroll_cycle_only_when_hand_reported():
    st = make_state(hp=45, inv=[("Paleberry", "Desc_Berry", 2)])
    c = FakeClient(st, equip_hook=False, hand_cycle=["Xeno-Zapper", "Paleberry"])
    c.hand = "Xeno-Zapper"
    st["pioneer"]["hand_item"] = "Xeno-Zapper"
    rep = healer(c).execute_physical_eat(st)
    assert rep["ok"]
    assert rep["attempts"][0]["equip"].startswith("scroll:")


def test_eat_reports_failure_when_hp_does_not_change():
    st = make_state(hp=45, inv=[("Paleberry", "Desc_Berry", 2)])
    c = FakeClient(st, equip_hook=True, eat_works=False)
    rep = healer(c).execute_physical_eat(st)
    assert not rep["ok"]
    assert "did not change" in rep["reason"]
    assert "H" in c.keys()  # still restores the hand


def test_eat_nothing_planned_when_healthy():
    st = make_state(hp=90, inv=[("Paleberry", "Desc_Berry", 2)])
    c = FakeClient(st, equip_hook=True)
    rep = healer(c).execute_physical_eat(st)
    assert not rep["ok"] and c.keys() == []


def test_module_level_execute_hook():
    st = make_state(hp=45, inv=[("Paleberry", "Desc_Berry", 2)])
    c = FakeClient(st, equip_hook=True)
    rep = fh.execute_physical_eat(c, st, sleep=lambda s: None, eat_animation_s=0.0, verify_timeout_s=0.0)
    assert rep["ok"]


def test_missing_equip_endpoint_is_probed_once():
    st = make_state(hp=38.7, inv=[("Beryl Nut", "Desc_Nut", 5)])
    c = FakeClient(st, equip_hook=False)
    h = healer(c)
    h.execute_physical_eat(st)
    probes_first = sum(1 for x in c.calls if x[1] in fh.EQUIP_HAND_PATHS)
    h.execute_physical_eat(st)
    probes_total = sum(1 for x in c.calls if x[1] in fh.EQUIP_HAND_PATHS)
    assert probes_first == len(fh.EQUIP_HAND_PATHS)
    assert probes_total == probes_first


# ------------------------------------------------------------ foraging execution

def test_execute_forage_walks_and_picks_with_e():
    st = make_state(hp=30)
    c = FakeClient(st)
    c.bush_item = "Paleberry"
    spot = fh.ForageSpot(id="bush1", item="Paleberry", x=1500, y=0, z=0, distance=1500, source="nearby_forage")
    rep = healer(c).execute_forage(st, spot)
    assert c.moves == [(1500, 0, 0)]
    assert "E" in c.keys()
    assert rep["ok"]


def test_execute_forage_reports_nothing_gained():
    st = make_state(hp=30)
    c = FakeClient(st)
    spot = fh.ForageSpot(id="bush1", item="Paleberry", x=1500, y=0, z=0, distance=1500)
    rep = healer(c).execute_forage(st, spot)
    assert not rep["ok"]


def test_heal_tick_forage_then_eat():
    st = make_state(hp=30, nearby_forage=[{"id": "bush1", "item": "Paleberry",
                                           "position": {"x": 800, "y": 0, "z": 0}}])
    c = FakeClient(st, equip_hook=True)
    c.bush_item = "Paleberry"
    out = healer(c).heal_tick(st)
    assert out["plan"]["action"] == "forage"
    assert out["result"]["ok"]
    assert out["eat_after_forage"]["ok"]
    assert c.state["pioneer"]["health"] == pytest.approx(40.0)


def test_remember_healing_pickup_marks_depleted_not_target():
    st = make_state(hp=30, last_pickup={"item": "Beryl Nut", "kind": "berry", "amount": 2,
                                        "position": {"x": 700, "y": 0, "z": 0}})
    h = healer(FakeClient(st))
    h.remember_pickup(st)
    assert h.known_bushes == []
    assert h.depleted.is_depleted((700.0, 0.0, 0.0))
    out = h.heal_tick(st)
    assert out["plan"]["action"] == "no_healing_available"


# ------------------------------------------------------------ walk E tapping

class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def walking_state(**extra):
    st = make_state(hp=80)
    st.update(extra)
    return st


def test_walk_tap_allowed_while_walking():
    ok, reason = fh.should_tap_e_while_walking(walking_state())
    assert ok, reason


@pytest.mark.parametrize("extra,ctx", [
    ({"is_mining": True}, None),
    ({"build_gun_equipped": True}, None),
    ({"autopilot_paused": True}, None),
    ({}, {"in_combat": True}),
    ({}, {"retreating": True}),
    ({}, {"ui_open": True}),
    ({"movement": {"status": "arrived", "has_target": False}}, None),
    ({"opportunistic_pickup": False}, None),
    ({}, {"eating": True}),
])
def test_walk_tap_blocked(extra, ctx):
    ok, _ = fh.should_tap_e_while_walking(walking_state(**extra), ctx)
    assert not ok


def test_walk_tap_blocked_when_dead():
    ok, _ = fh.should_tap_e_while_walking(walking_state(pioneer={"present": True, "health": 0, "max_health": 100}))
    assert not ok


def test_walk_tap_blocked_near_hostile():
    st = walking_state(nearby_creatures=[{"id": "hog", "distance": 1200, "state": "attacking"}])
    ok, reason = fh.should_tap_e_while_walking(st)
    assert not ok and "combat" in reason


def test_tapper_taps_e_once_per_interval():
    c = FakeClient(walking_state())
    clock = FakeClock()
    t = fh.WalkPickupTapper(c, interval_s=0.35, clock=clock)
    st = walking_state()
    assert t.tap_tick(st)
    assert not t.tap_tick(st)          # too soon
    clock.t += 0.4
    assert t.tap_tick(st)
    assert t.taps == 2
    e_calls = [x for x in c.calls if x[1] == "/api/input/key"]
    assert all(x[2]["key"] == "E" and x[2]["action"] == "tap" for x in e_calls)


def test_tapper_never_taps_while_mining():
    c = FakeClient(walking_state())
    t = fh.WalkPickupTapper(c, clock=FakeClock())
    assert not t.tap_tick(walking_state(is_mining=True))
    assert c.calls == []


# ------------------------------------------------------------ low-HP berry hunt

def test_needs_berry_hunt_low_hp_no_items():
    assert fh.needs_berry_hunt(make_state(hp=31))
    assert not fh.needs_berry_hunt(make_state(hp=31, inv=[("Beryl Nut", "Desc_Nut", 1)]))
    assert not fh.needs_berry_hunt(make_state(hp=80))
    assert not fh.needs_berry_hunt(make_state(hp=0))


def test_sweep_points_skip_danger():
    pts = fh.sweep_points((0.0, 0.0, 0.0))
    assert len(pts) == len(fh.SWEEP_RADII_CM) * fh.SWEEP_DIRECTIONS
    safe = fh.sweep_points((0.0, 0.0, 0.0), [(1200.0, 0.0, 500.0)])
    assert len(safe) < len(pts)
    assert all(math.hypot(x - 1200.0, y) > 500.0 for x, y, _ in safe)


def hunt_client(hp=31.0):
    st = make_state(hp=hp, inv=[("Leaves", "Desc_Leaves", 14)])
    st["movement"] = {"status": "moving", "has_target": True}
    return FakeClient(st), st


def test_hunt_walks_and_taps_e_instead_of_standing_still():
    c, st = hunt_client(31)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    rep = h.tick(st)
    assert not rep["done"]
    assert rep["status"] == "hunting"
    assert len(c.moves) == 1 and c.moves[0] != (0.0, 0.0, 0.0)
    assert "E" in c.keys()
    assert rep["objective"] == fh.HUNT_LABEL


def test_hunt_advances_sweep_when_leg_arrives():
    c, st = hunt_client(31)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    h.tick(st)
    first = c.moves[-1]
    for _ in range(fh.EMPTY_TICKS_LIMIT + 1):   # fake client moved to the goal -> arrived, nothing new
        h.tick(c.get_state())
    assert len(c.moves) == 2
    assert c.moves[-1] != first


def test_hunt_goes_to_known_bush_avoiding_danger():
    c, st = hunt_client(31)
    st["nearby_forage"] = [
        {"id": "danger_bush", "item": "Paleberry", "position": {"x": 900, "y": 0, "z": 0}},
        {"id": "safe_bush", "item": "Beryl Nut", "position": {"x": 0, "y": 3000, "z": 0}},
    ]
    c.state = copy.deepcopy(st)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    rep = h.tick(st, danger_zones=[{"x": 900, "y": 0, "radius": 600}])
    assert rep["leg"] == "bush:Beryl Nut"
    assert c.moves[-1] == (0.0, 3000.0, 0.0)


def test_hunt_done_when_hp_safe():
    c, st = hunt_client(75)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    h.active = True
    rep = h.tick(st)
    assert rep["done"] and rep["status"] == "healed"
    assert c.moves == []


def test_hunt_pauses_while_in_danger():
    c, st = hunt_client(25)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    rep = h.tick(st, {"retreating": True})
    assert rep["status"] == "paused_danger"
    assert c.moves == []


def test_hunt_eats_immediately_after_picking_berries_when_possible():
    c, st = hunt_client(31)
    c.equip_hook = True
    c._set_count("Paleberry", 2)
    st = c.get_state()
    h = fh.BerryHunter(c, healer=healer(c), clock=lambda: 0.0)
    rep = h.tick(st)
    assert rep["eat"]["ok"]
    assert rep["hp"] > 31


def test_hunt_keeps_moving_if_carrying_but_cannot_eat():
    c, st = hunt_client(31)
    c._set_count("Paleberry", 2)
    st = c.get_state()
    h = fh.BerryHunter(c, healer=healer(c), clock=lambda: 0.0)
    rep = h.tick(st)
    assert not rep["eat"]["ok"]
    assert "LeftMouseButton" not in c.keys()
    assert len(c.moves) == 1


# ------------------------------------------------------------ depleted spots

PICKED_BUSH = {"item": "Paleberry", "kind": "berry", "amount": 1, "time": 9616.35,
              "position": {"x": -57210, "y": 256110, "z": -3880}}


def live_stuck_state(hp=49.0):
    st = make_state(hp=hp, pos=(-57243.0, 256551.0, -3797.0))
    st["movement"] = {"status": "arrived", "has_target": False}
    st["last_pickup"] = dict(PICKED_BUSH)
    return st


def test_already_picked_last_pickup_is_depleted_and_never_camped():
    st = live_stuck_state()
    c = FakeClient(st)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    goals = []
    for _ in range(12):
        rep = h.tick(c.get_state())
        if "goal" in rep:
            goals.append((rep["goal"]["x"], rep["goal"]["y"], rep["leg"]))
    assert h.healer.depleted.is_depleted((-57210.0, 256110.0, -3880.0))
    assert goals, "hunt should move"
    for x, y, leg in goals:
        assert not leg.startswith("bush:"), leg
        assert math.hypot(x + 57210.0, y - 256110.0) > fh.DEPLETED_RADIUS_CM


def test_plan_does_not_target_last_pickup_area():
    plan = fh.plan_heal_or_forage(live_stuck_state())
    assert plan.action == "no_healing_available"


def test_arrive_at_empty_bush_moves_on_after_three_empty_ticks():
    st = make_state(hp=31, nearby_forage=[{"id": "b1", "item": "Paleberry",
                                           "position": {"x": 1000, "y": 0, "z": 0}}])
    c = FakeClient(st)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    rep = h.tick(st)
    assert rep["leg"] == "bush:Paleberry"
    legs = []
    for _ in range(fh.EMPTY_TICKS_LIMIT + 1):
        rep = h.tick(c.get_state())
        legs.append(rep.get("leg"))
    assert h.healer.depleted.is_depleted((1000.0, 0.0, 0.0))
    assert legs[-1].startswith("sweep:"), legs
    assert c.moves[-1] != (1000.0, 0.0, 0.0)


def test_productive_bush_is_not_marked_depleted_while_yielding():
    st = make_state(hp=31, nearby_forage=[{"id": "b1", "item": "Beryl Nut",
                                           "position": {"x": 1000, "y": 0, "z": 0}}])
    c = FakeClient(st)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    h.tick(st)
    for i in range(4):
        c._set_count("Beryl Nut", i + 1)   # each tick yields a nut
        rep = h.tick(c.get_state())
    assert not h.healer.depleted.is_depleted((1000.0, 0.0, 0.0))


class JumpClient(FakeClient):
    """move() does not teleport: position only changes when the test moves it."""

    def move(self, x, y, z, acceptance_radius=200.0):
        self.moves.append((x, y, z))
        return {"ok": True}


def test_empty_sweep_point_moves_outward_and_never_returns():
    st = make_state(hp=31)
    c = JumpClient(st)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    h.tick(st)
    seen_goals = []
    for _ in range(30):
        goal = h.leg_target
        if goal is not None:
            c.state["pioneer"]["position"] = {"x": goal[0], "y": goal[1], "z": goal[2]}
            if goal not in seen_goals:
                seen_goals.append(goal)
        rep = h.tick(c.get_state())
    assert len(seen_goals) >= 6
    for g in seen_goals:
        assert h.healer.depleted.is_depleted(g) or g == h.leg_target


class LeafTapClient(JumpClient):
    """E taps at a leaves spot give nothing (already picked foliage)."""


def test_depleted_marking_applies_to_leaves_and_foliage_pickups():
    st = make_state(hp=31, pos=(0.0, 0.0, 0.0),
                    last_pickup={"item": "Leaves", "kind": "foliage", "amount": 4,
                                 "position": {"x": 300, "y": 0, "z": 0}})
    c = LeafTapClient(st)
    h = fh.BerryHunter(c, clock=lambda: 0.0)
    h.tick(st)
    assert h.healer.depleted.is_depleted((300.0, 0.0, 0.0))
    for m in c.moves:
        assert math.hypot(m[0] - 300.0, m[1]) > fh.DEPLETED_RADIUS_CM


def test_foliage_helpers():
    assert fh.is_foliage_pickup({"item": "Wood", "kind": "foliage"})
    assert fh.is_foliage_pickup({"item": "Bacon Agaric"})
    assert not fh.is_foliage_pickup({"item": "Iron Ore", "kind": "dropped_item"})
    st = make_state(inv=[("Leaves", "Desc_Leaves", 5), ("Paleberry", "Desc_Berry", 2), ("Iron Ore", "Desc_OreIron", 9)])
    counts = fh.collectible_counts(st)
    assert counts.get("Leaves") == 5 and counts.get("Paleberry") == 2 and "Iron Ore" not in counts


# ------------------------------------------------------------ C++ equip_hand hook (GAM-36)

class HookClient(FakeClient):
    """Fake mod exposing PioneerClient.equip_hand() and pioneer.active_equipment in /api/state."""

    def __init__(self, state, hand="Xeno-Zapper", hook_ok=True, actually_equips=True, reports_hand=True):
        super().__init__(state, equip_hook=True)
        self.hand = hand
        self.hook_ok = hook_ok
        self.actually_equips = actually_equips
        self.reports_hand = reports_hand
        self.equip_calls = []

    def _request(self, method, path, json=None, params=None):
        if path in fh.EQUIP_HAND_PATHS and not self.hook_ok:
            self.calls.append((method, path, json))
            return {'ok': False, 'status_code': 409, 'reason': 'item_not_in_inventory'}
        return super()._request(method, path, json, params)

    def get_state(self, peek=False):
        st = copy.deepcopy(self.state)
        if self.reports_hand:
            st["pioneer"]["active_equipment"] = self.hand
        return st

    def equip_hand(self, item_name):
        self.equip_calls.append(item_name)
        self.calls.append(("POST", "/api/physical/equip_hand", {"item": item_name}))
        if not self.hook_ok or self._count(fh.canonical_item(item_name) or item_name) <= 0:
            return {"ok": False, "status_code": 404, "reason": "item_not_in_inventory"}
        if self.actually_equips:
            self.hand = item_name
        return {"ok": True, "status_code": 200, "equipped": item_name, "slot": "ES_ARMS",
                "confirmed_in_hand": True, "active_equipment": self.hand}


def test_client_equip_hand_posts_item():
    from agent.client import PioneerClient

    c = PioneerClient.__new__(PioneerClient)
    seen = []

    def fake_request(method, path, json=None, params=None):
        seen.append((method, path, json))
        return {"ok": True, "equipped": json["item"], "slot": "ES_ARMS"}

    c._request = fake_request
    resp = c.equip_hand("Paleberry")
    assert seen == [("POST", "/api/physical/equip_hand", {"item": "Paleberry"})]
    assert resp["ok"] and resp["slot"] == "ES_ARMS"


def test_full_equip_verify_click_eat_flow_via_client_equip_hand():
    st = make_state(hp=45, inv=[("Paleberry", "Desc_Berry", 2)])
    c = HookClient(st, hand="Xeno-Zapper")
    rep = healer(c).execute_physical_eat(st)
    assert rep["ok"]
    assert c.equip_calls[0] == "Paleberry"
    assert rep["attempts"][0]["equip"] == "equip_hand_endpoint_verified"
    # equip happens before the Left Click that eats
    paths = [x[1] for x in c.calls]
    first_click = next(i for i, x in enumerate(c.calls)
                       if x[1] == "/api/input/key" and x[2]["key"] == "LeftMouseButton")
    assert paths.index("/api/physical/equip_hand") < first_click
    assert rep["hp_after"] > 45


@pytest.mark.parametrize("item,cls", [("Beryl Nut", "Desc_Nut"), ("Bacon Agaric", "Desc_Shroom")])
def test_equip_hand_eats_nuts_and_agaric(item, cls):
    st = make_state(hp=30, inv=[(item, cls, 2)])
    c = HookClient(st, hand="")
    rep = healer(c).execute_physical_eat(st)
    assert rep["ok"] and rep["eaten"][0] == item
    assert c.equip_calls[0] == item


def test_no_left_click_when_state_shows_other_item_in_hand():
    st = make_state(hp=45, inv=[("Paleberry", "Desc_Berry", 2)])
    c = HookClient(st, hand="Xeno-Zapper", actually_equips=False)
    rep = healer(c).execute_physical_eat(st)
    assert not rep["ok"]
    assert "LeftMouseButton" not in c.keys()
    assert rep["attempts"][0]["equip"] == "equip_hand_endpoint_not_confirmed_in_hand"
    assert c.state["pioneer"]["health"] == 45


def test_equip_hand_failure_blocks_left_click():
    st = make_state(hp=45, inv=[("Paleberry", "Desc_Berry", 2)])
    c = HookClient(st, hand="Xeno-Zapper", hook_ok=False)
    rep = healer(c).execute_physical_eat(st)
    assert not rep["ok"]
    assert "LeftMouseButton" not in c.keys()
    assert rep["attempts"][0]["equip"] == "equip_hand_endpoint_failed"


def test_equip_hand_trusted_when_hand_not_reported():
    st = make_state(hp=45, inv=[("Paleberry", "Desc_Berry", 2)])
    c = HookClient(st, reports_hand=False)
    rep = healer(c).execute_physical_eat(st)
    assert rep["ok"]
    assert rep["attempts"][0]["equip"] == "equip_hand_endpoint"


def test_already_in_hand_from_active_equipment_skips_hook():
    st = make_state(hp=45, inv=[("Paleberry", "Desc_Berry", 2)])
    c = HookClient(st, hand="Paleberry")
    st["pioneer"]["active_equipment"] = "Paleberry"
    rep = healer(c).execute_physical_eat(st)
    assert rep["ok"] and rep["attempts"][0]["equip"] == "already_in_hand"
    assert c.equip_calls == []


def test_hand_item_reads_active_equipment_dict_and_holstered():
    assert fh.hand_item({"pioneer": {"active_equipment": "Paleberry"}}) == "Paleberry"
    assert fh.hand_item({"pioneer": {"active_equipment": {"item": "Beryl Nut"}}}) == "Beryl Nut"
    assert fh.hand_item({"pioneer": {"active_equipment": "", "hands_holstered": True}}) == ""
