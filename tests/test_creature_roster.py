import json
from pathlib import Path

from agent import creature_roster as cr


def snap(roster=None, nearby=None):
    s = {"ok": True, "pioneer": {"health": 80}}
    if roster is not None:
        s["creature_roster"] = roster
    if nearby is not None:
        s["nearby_creatures"] = nearby
        s["hostiles"] = nearby
    return s


def test_discovers_classes_dynamically_without_hardcoding():
    states = [
        snap({"Char_FutureBeast_C": 4, "Char_SpaceRabbit_C": 9},
             [{"class_name": "Char_FutureBeast_C", "distance": 1500, "passive": False}]),
        snap({"Char_FutureBeast_C": 6}, [{"class_name": "Char_SpaceRabbit_C", "distance": 8000, "passive": True}]),
    ]
    roster = cr.build_roster(states)
    names = {c["class_name"] for c in roster["classes"]}
    assert names == {"Char_FutureBeast_C", "Char_SpaceRabbit_C"}
    beast = next(c for c in roster["classes"] if c["class_name"] == "Char_FutureBeast_C")
    assert beast["world_count"] == 6
    assert beast["nearby_observations"] == 1
    assert beast["hostile_observations"] == 1
    assert beast["min_distance_cm"] == 1500


def test_unknown_encounters_are_not_invented_as_classes():
    profile = {"combat_encounters": [
        {"creature": "unknown (no creature list in /api/state)", "hp_lost": 20.0, "outcome": "fought_off"},
        {"creature": "unknown (no creature list in /api/state)", "hp_lost": 17.0, "outcome": "retreated"},
    ]}
    roster = cr.build_roster([], profile)
    assert roster["class_count"] == 0
    assert roster["unattributed_encounters"]["count"] == 2
    assert roster["unattributed_encounters"]["damage_taken"] == 37.0


def test_named_encounters_rank_by_frequency_damage_and_proximity():
    states = [snap({"Char_A_C": 1, "Char_B_C": 1}, [
        {"class_name": "Char_A_C", "distance": 1000},
        {"class_name": "Char_B_C", "distance": 11000},
    ])]
    profile = {"combat_encounters": [
        {"creature": "Char_A_C", "hp_lost": 30.0, "outcome": "died"},
        {"creature": "Char_A_C", "hp_lost": 10.0, "outcome": "retreated"},
        {"creature": "Char_B_C", "hp_lost": 5.0, "outcome": "fought_off"},
    ]}
    roster = cr.build_roster(states, profile)
    assert [c["class_name"] for c in roster["classes"]] == ["Char_A_C", "Char_B_C"]
    top = roster["classes"][0]
    assert top["rank"] == 1 and top["encounters"] == 2 and top["damage_taken"] == 40.0
    assert top["outcomes"] == {"died": 1, "retreated": 1}


def test_log_used_only_when_profile_has_no_encounters():
    log = "\n".join([
        "[combat] END: retreated; outcome retreated; HP lost 16.4, swings 2",
        "[combat] END: x; outcome fought_off; HP lost 20.0, swings 12; creature=Char_Log_C",
    ])
    recs = cr.parse_combat_log(log)
    assert len(recs) == 2 and recs[1]["creature"] == "Char_Log_C"
    roster = cr.build_roster([], {"combat_encounters": []}, [log])
    assert roster["unattributed_encounters"]["count"] == 1
    assert roster["classes"][0]["class_name"] == "Char_Log_C"
    roster2 = cr.build_roster([], {"combat_encounters": [{"creature": "unknown", "hp_lost": 1}]}, [log])
    assert roster2["class_count"] == 0


def test_roster_list_form_and_write(tmp_path: Path):
    states = [snap([{"class_name": "Char_List_C", "count": 3}])]
    roster = cr.build_roster(states)
    assert roster["classes"][0]["world_count"] == 3
    out = tmp_path / "agent_state" / "creature_roster.json"
    cr.write_roster(roster, out)
    assert json.loads(out.read_text())["class_count"] == 1


def test_cli_writes_output(tmp_path: Path):
    s = tmp_path / "snap.json"
    s.write_text(json.dumps(snap({"Char_Cli_C": 2})))
    out = tmp_path / "creature_roster.json"
    rc = cr.main(["--no-live", "--snapshot", str(s), "--profile", str(tmp_path / "none.json"),
                  "--log", str(tmp_path / "none.log"), "--out", str(out)])
    assert rc == 0
    assert json.loads(out.read_text())["classes"][0]["class_name"] == "Char_Cli_C"
