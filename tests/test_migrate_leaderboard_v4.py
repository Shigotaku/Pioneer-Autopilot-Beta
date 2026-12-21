"""Leaderboard migration copy: old rating 3 (+50) -> 4, source never modified."""
import json

import pytest

from scripts.migrate_leaderboard_v4 import migrate


def test_migrate_remaps_old_3_to_4_and_keeps_source_bytes(tmp_path):
    src = tmp_path / "run_leaderboard.jsonl"
    rows = [
        {"run_id": "a", "manual_ratings": [1, 1], "breakdown": {"manual_rating": -100.0}},
        {"run_id": "b", "manual_ratings": [2, 2, 3, 1], "breakdown": {"manual_rating": -50.0}},
        {"run_id": "c", "manual_ratings": [], "breakdown": {"manual_rating": 0.0}},
    ]
    src.write_bytes(b"".join(json.dumps(r, separators=(", ", ": ")).encode() + b"\r\n" for r in rows))
    before = src.read_bytes()
    dst = tmp_path / "run_leaderboard_v4_migrated.jsonl"

    assert migrate(src, dst) == (3, 1)

    assert src.read_bytes() == before
    out = [json.loads(l) for l in dst.read_bytes().splitlines()]
    assert [r["manual_ratings"] for r in out] == [[1, 1], [2, 2, 4, 1], []]
    assert [r["breakdown"] for r in out] == [r["breakdown"] for r in rows]   # scores unchanged
    assert dst.read_bytes().count(b"\r\n") == 3                               # line endings kept


def test_migrate_refuses_to_write_over_the_source(tmp_path):
    src = tmp_path / "run_leaderboard.jsonl"
    src.write_text('{"manual_ratings": [3]}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        migrate(src, tmp_path / "." / "run_leaderboard.jsonl")
    assert src.read_text(encoding="utf-8") == '{"manual_ratings": [3]}\n'
