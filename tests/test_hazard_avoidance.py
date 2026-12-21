import json
import math

import pytest

from agent import hazard_avoidance as hz


CLOUD = (-58690.0, 248924.0, -3701.0)


def st(hp, x, y, t, z=-3701.0, yaw=90.0, **extra):
    s = {
        "game_time_seconds": t,
        "pioneer": {"position": {"x": x, "y": y, "z": z}, "rotation": {"yaw": yaw}, "health": hp},
    }
    s.update(extra)
    return s


def feed(tracker, frames, **kw):
    return [tracker.update(f, **kw) for f in frames]


# --- detection: inferred drain ------------------------------------------------
def test_two_steady_drain_ticks_without_hostile_detect_poison():
    tr = hz.PoisonHazardTracker()
    out = feed(tr, [st(31, -58000, 248300, 0), st(27, -58200, 248500, 1), st(23, -58400, 248700, 2)])
    assert out[0]["poison_detected"] is False
    assert out[1]["poison_detected"] is False  # only one drain tick so far
    assert out[2]["poison_detected"] is True
    assert out[2]["source"] == "steady_hp_drain"
    assert out[2]["drain_streak"] == 2


def test_single_drain_tick_is_not_enough():
    tr = hz.PoisonHazardTracker()
    out = feed(tr, [st(31, 0, 0, 0), st(27, 100, 0, 1)])
    assert not out[-1]["poison_detected"]


def test_creature_hits_of_ten_hp_are_not_poison():
    tr = hz.PoisonHazardTracker()
    out = feed(tr, [st(40, 0, 0, 0), st(30, 50, 0, 1), st(20, 100, 0, 2), st(10, 150, 0, 3)])
    assert all(not o["poison_detected"] for o in out)


def test_drain_with_nearby_hostile_is_attributed_to_combat():
    tr = hz.PoisonHazardTracker()
    hostile = {"nearby_creatures": [{"class": "Hog", "position": {"x": 800, "y": 0, "z": 0}, "health": 20}]}
    out = feed(tr, [st(31, 0, 0, 0, **hostile), st(27, 100, 0, 1, **hostile), st(23, 200, 0, 2, **hostile)])
    assert all(not o["poison_detected"] for o in out)


def test_hostile_by_distance_field_and_far_hostile_ignored():
    tr = hz.PoisonHazardTracker()
    near = {"hostiles": [{"distance_cm": 1500}]}
    out = feed(tr, [st(31, 0, 0, 0, **near), st(27, 0, 100, 1, **near), st(23, 0, 200, 2, **near)])
    assert not out[-1]["poison_detected"]

    tr2 = hz.PoisonHazardTracker()
    far = {"hostiles": [{"distance_cm": 9000}]}
    out2 = feed(tr2, [st(31, 0, 0, 0, **far), st(27, 0, 100, 1, **far), st(23, 0, 200, 2, **far)])
    assert out2[-1]["poison_detected"]


def test_dead_hostile_does_not_block_detection():
    tr = hz.PoisonHazardTracker()
    dead = {"nearby_creatures": [{"distance_cm": 500, "health": 0}]}
    out = feed(tr, [st(31, 0, 0, 0, **dead), st(27, 0, 100, 1, **dead), st(23, 0, 200, 2, **dead)])
    assert out[-1]["poison_detected"]


def test_healing_resets_streak():
    tr = hz.PoisonHazardTracker()
    out = feed(tr, [st(31, 0, 0, 0), st(27, 0, 100, 1), st(30, 0, 200, 2), st(26, 0, 300, 3)])
    assert not out[-1]["poison_detected"]


def test_slow_regen_or_no_damage_never_detects():
    tr = hz.PoisonHazardTracker()
    out = feed(tr, [st(20 + i * 0.5, 0, i * 100, i) for i in range(6)])
    assert all(not o["poison_detected"] for o in out)


def test_respawn_teleport_resets_streak():
    tr = hz.PoisonHazardTracker()
    out = feed(tr, [st(31, 0, 0, 0), st(27, 0, 100, 1), st(23, 50000, 50000, 2), st(19, 50000, 50100, 3), st(15, 50000, 50200, 4)])
    assert not out[2]["poison_detected"]
    assert not out[3]["poison_detected"]  # only one fresh drain tick
    assert out[4]["poison_detected"]  # two fresh drain ticks after the jump


def test_dead_pioneer_reports_nothing_and_resets():
    tr = hz.PoisonHazardTracker()
    feed(tr, [st(10, 0, 0, 0), st(6, 0, 100, 1), st(2, 0, 200, 2)])
    assert tr.in_hazard
    out = tr.update(st(0, 0, 200, 3))
    assert out["poison_detected"] is False and out["reason"] == "dead"
    assert tr.drain_streak == 0 and not tr.in_hazard


# --- detection: explicit state lists -----------------------------------------
@pytest.mark.parametrize("key", ["nearby_hazards", "poison_clouds"])
def test_explicit_hazard_list_detects_immediately(key):
    tr = hz.PoisonHazardTracker()
    hz_list = {key: [{"type": "poison_gas", "x": CLOUD[0], "y": CLOUD[1], "z": CLOUD[2], "radius_cm": 2200}]}
    out = tr.update(st(31, -58000, 248500, 0, **hz_list), known_zones=[])
    assert out["poison_detected"] is True
    assert out["source"] == "state_hazard_list"
    assert out["zone"]["x"] == CLOUD[0]


def test_explicit_hazard_far_away_is_not_inside():
    tr = hz.PoisonHazardTracker()
    far = {"poison_clouds": [{"type": "poison_gas", "position": {"x": 0, "y": 0, "z": 0}, "radius_cm": 1000}]}
    out = tr.update(st(31, 50000, 50000, 0, **far), known_zones=[])
    assert out["poison_detected"] is False


def test_non_poison_hazard_entries_ignored():
    assert hz.hazards_from_state({"nearby_hazards": [{"type": "water", "x": 0, "y": 0}]}) == []
    assert len(hz.hazards_from_state({"nearby_hazards": [{"class": "BP_GasPillar_C", "x": 0, "y": 0}]})) == 1


def test_gas_flag_detects():
    tr = hz.PoisonHazardTracker()
    s = st(31, 0, 0, 0)
    s["pioneer"]["in_gas_cloud"] = True
    out = tr.update(s, known_zones=[])
    assert out["poison_detected"] and out["source"] == "state_gas_flag"


def test_known_zone_triggers_before_any_damage():
    tr = hz.PoisonHazardTracker()
    zones = [dict(hz.OBSERVED_POISON_CLOUD)]
    out = tr.update(st(100, -58000, 248600, 0), known_zones=zones)
    assert out["poison_detected"] and out["source"] == "known_hazard_zone"


# --- reverse-out escape --------------------------------------------------------
def test_reverse_escape_steps_2500_back_along_entry_heading():
    esc = hz.compute_reverse_escape((0.0, 0.0, 5.0), (1.0, 0.0))
    assert esc["x"] == pytest.approx(-2500.0)
    assert esc["y"] == pytest.approx(0.0)
    assert esc["mode"] == "reverse"
    esc2 = hz.compute_reverse_escape((0.0, 0.0, 5.0), 90.0)  # yaw 90 = +Y
    assert esc2["x"] == pytest.approx(0.0, abs=1e-6)
    assert esc2["y"] == pytest.approx(-2500.0)


def test_tracker_escape_uses_movement_direction_into_cloud():
    tr = hz.PoisonHazardTracker()
    # walking north (+Y) into the cloud
    frames = [st(31, -58690, 246000, 0), st(31, -58690, 246500, 0.5),
              st(27, -58690, 247000, 1.5), st(23, -58690, 247500, 2.5)]
    out = feed(tr, frames, known_zones=[])
    assert out[-1]["poison_detected"]
    esc = out[-1]["escape_target"]
    assert esc["mode"] == "reverse"
    assert esc["x"] == pytest.approx(-58690, abs=1.0)
    assert esc["y"] == pytest.approx(247500 - 2500, abs=1.0)


def test_escape_goes_away_from_center_when_reverse_stays_inside():
    zone = dict(hz.OBSERVED_POISON_CLOUD)
    # deep in the cloud, heading pointed outward already? use heading pointing across, past centre
    pos = (CLOUD[0] + 300, CLOUD[1], CLOUD[2])
    esc = hz.compute_reverse_escape(pos, (1.0, 0.0), zone=zone)  # reversing would go toward centre
    assert esc["mode"] == "away_from_center"
    assert math.hypot(esc["x"] - CLOUD[0], esc["y"] - CLOUD[1]) > 2200 + hz.ZONE_MARGIN_CM


def test_escape_without_heading_uses_zone_center():
    zone = dict(hz.OBSERVED_POISON_CLOUD)
    pos = (CLOUD[0], CLOUD[1] - 1000, CLOUD[2])
    esc = hz.compute_reverse_escape(pos, None, zone=zone)
    assert esc["y"] < pos[1]


# --- persistence ---------------------------------------------------------------
def _profile(tmp_path):
    p = tmp_path / "learned_profile.json"
    p.write_text(json.dumps({
        "combat_tactic": {"name": "survivor_angled_retreat"},
        "danger_zones": [{"x": 1, "y": 2, "z": 3}],
        "wall_zones": [],
        "version": 3,
    }), encoding="utf-8")
    return str(p)


def test_seed_preserves_all_other_keys(tmp_path):
    path = _profile(tmp_path)
    before = json.loads(open(path, encoding="utf-8").read())
    stored = hz.seed_observed_poison_cloud(path)
    after = json.loads(open(path, encoding="utf-8").read())
    for k, v in before.items():
        assert after[k] == v
    assert stored["x"] == CLOUD[0] and stored["radius_cm"] == 2200 and stored["label"] == "poison_gas"
    assert len(after["hazard_zones"]) == 1


def test_seed_is_idempotent_and_merges(tmp_path):
    path = _profile(tmp_path)
    hz.seed_observed_poison_cloud(path)
    hz.seed_observed_poison_cloud(path)
    hz.record_hazard_zone({"x": CLOUD[0] + 500, "y": CLOUD[1] - 300, "z": CLOUD[2], "label": "poison_gas"}, path)
    zones = hz.load_hazard_zones(path)
    assert len(zones) == 1
    assert zones[0]["hits"] == 3


def test_distinct_zone_added_separately(tmp_path):
    path = _profile(tmp_path)
    hz.seed_observed_poison_cloud(path)
    hz.record_hazard_zone({"x": 0, "y": 0, "z": 0, "label": "poison_gas"}, path)
    assert len(hz.load_hazard_zones(path)) == 2


def test_record_on_missing_profile_creates_it(tmp_path):
    path = str(tmp_path / "sub" / "learned_profile.json")
    hz.seed_observed_poison_cloud(path)
    assert hz.load_hazard_zones(path)[0]["label"] == "poison_gas"


def test_tracker_persists_discovered_zone_once(tmp_path):
    path = _profile(tmp_path)
    tr = hz.PoisonHazardTracker(profile_path=path)
    out = feed(tr, [st(31, 1000, 1000, 0), st(30, 1000, 1100, 0.2), st(27, 1000, 1300, 1.2),
                    st(23, 1000, 1500, 2.2), st(19, 1000, 1700, 3.2)])
    assert out[2]["poison_detected"] and out[2]["recorded"]
    assert out[3]["recorded"] is False and out[4]["recorded"] is False
    zones = hz.load_hazard_zones(path)
    assert len(zones) == 1 and zones[0]["label"] == "poison_gas"
    prof = json.loads(open(path, encoding="utf-8").read())
    assert prof["combat_tactic"]["name"] == "survivor_angled_retreat"


# --- detour --------------------------------------------------------------------
def _path_clear_of(points, zone, r):
    for a, b in zip(points, points[1:]):
        assert not hz._segment_circle_hit(a, b, (zone["x"], zone["y"]), r), (a, b)


def test_detour_when_cloud_blocks_straight_path():
    zone = dict(hz.OBSERVED_POISON_CLOUD)
    start = (CLOUD[0], CLOUD[1] - 6000, CLOUD[2])
    goal = (CLOUD[0], CLOUD[1] + 6000, CLOUD[2])
    d = hz.compute_hazard_detour(start, goal, [zone])
    assert d["detour"] is True
    assert d["side"] in ("left", "right")
    wp = (d["waypoint"]["x"], d["waypoint"]["y"])
    assert abs(wp[0] - CLOUD[0]) >= 2200
    r = 2200 + hz.ZONE_MARGIN_CM * 0.5
    _path_clear_of([start, wp, goal], zone, r)


def test_no_detour_when_path_clear():
    zone = dict(hz.OBSERVED_POISON_CLOUD)
    start = (CLOUD[0] + 8000, CLOUD[1] - 6000, CLOUD[2])
    goal = (CLOUD[0] + 8000, CLOUD[1] + 6000, CLOUD[2])
    d = hz.compute_hazard_detour(start, goal, [zone])
    assert d["detour"] is False
    assert d["waypoint"] == {"x": goal[0], "y": goal[1], "z": goal[2]}


def test_no_detour_with_no_zones():
    d = hz.compute_hazard_detour((0, 0, 0), (1000, 0, 0), [])
    assert d["detour"] is False
    d2 = hz.compute_hazard_detour((0, 0, 0), (1000, 0, 0), None)
    assert d2["detour"] is False


def test_detour_accepts_profile_dict():
    prof = {"hazard_zones": [dict(hz.OBSERVED_POISON_CLOUD)], "combat_tactic": {}}
    start = (CLOUD[0] - 5000, CLOUD[1], CLOUD[2])
    goal = (CLOUD[0] + 5000, CLOUD[1], CLOUD[2])
    assert hz.compute_hazard_detour(start, goal, prof)["detour"] is True


def test_detour_picks_side_away_from_second_cloud():
    zone = dict(hz.OBSERVED_POISON_CLOUD)
    # second cloud just to the left (+X side when travelling +Y is right; left is -X)
    second = {"x": CLOUD[0] - 3200, "y": CLOUD[1], "z": CLOUD[2], "radius_cm": 2200, "label": "poison_gas"}
    start = (CLOUD[0], CLOUD[1] - 7000, CLOUD[2])
    goal = (CLOUD[0], CLOUD[1] + 7000, CLOUD[2])
    d = hz.compute_hazard_detour(start, goal, [zone, second])
    assert d["detour"]
    assert d["waypoint"]["x"] > CLOUD[0]


def test_goal_inside_cloud_is_blocked():
    zone = dict(hz.OBSERVED_POISON_CLOUD)
    d = hz.compute_hazard_detour((CLOUD[0], CLOUD[1] - 6000, CLOUD[2]), CLOUD, [zone])
    assert d["detour"] is True


def test_zone_far_above_is_ignored():
    zone = dict(hz.OBSERVED_POISON_CLOUD, z=CLOUD[2] + 9000)
    start = (CLOUD[0], CLOUD[1] - 6000, CLOUD[2])
    goal = (CLOUD[0], CLOUD[1] + 6000, CLOUD[2])
    assert hz.compute_hazard_detour(start, goal, [zone])["detour"] is False


def test_inside_hazard_zone():
    zones = [dict(hz.OBSERVED_POISON_CLOUD)]
    assert hz.inside_hazard_zone((CLOUD[0] + 100, CLOUD[1], CLOUD[2]), zones) is not None
    assert hz.inside_hazard_zone((CLOUD[0] + 5000, CLOUD[1], CLOUD[2]), zones) is None


def test_advise_returns_detour_when_not_in_gas():
    tr = hz.PoisonHazardTracker()
    zones = [dict(hz.OBSERVED_POISON_CLOUD)]
    goal = (CLOUD[0], CLOUD[1] + 6000, CLOUD[2])
    res = hz.advise(st(100, CLOUD[0], CLOUD[1] - 6000, 0), tr, goal=goal, known_zones=zones)
    assert res["poison_detected"] is False
    assert res["detour"]["detour"] is True


def test_leaving_cloud_clears_state():
    tr = hz.PoisonHazardTracker()
    zones = [dict(hz.OBSERVED_POISON_CLOUD)]
    tr.update(st(50, CLOUD[0], CLOUD[1], 0), known_zones=zones)
    assert tr.in_hazard
    out = tr.update(st(50, CLOUD[0], CLOUD[1] - 5000, 1), known_zones=zones)
    assert out["poison_detected"] is False and not tr.in_hazard
