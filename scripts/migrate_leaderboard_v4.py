"""Copy a run leaderboard to a new file, remapping old-scale ratings to the 1-4 scale.

Old scale: 1 = final warning (0), 2 = bad job (-50), 3 = good job (+50).
New scale: 1 = -50, 2 = 0, 3 = +25, 4 = +50. Only old 3 (+50) becomes 4 (+50); 1 and 2 are
copied unchanged. The source file is only read, never written.

Usage: python scripts/migrate_leaderboard_v4.py [SOURCE] [DEST]
Defaults: agent_state/run_leaderboard.jsonl -> agent_state/run_leaderboard_v4_migrated.jsonl
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SRC = ROOT / "agent_state" / "run_leaderboard.jsonl"
DEFAULT_DST = ROOT / "agent_state" / "run_leaderboard_v4_migrated.jsonl"


def migrate(src: Path, dst: Path) -> tuple[int, int]:
    """Write the migrated copy. Returns (entries, ratings remapped 3 -> 4)."""
    src, dst = Path(src), Path(dst)
    if src.resolve() == dst.resolve():
        raise ValueError(f"refusing to overwrite the source leaderboard: {src}")
    out, entries, remapped = [], 0, 0
    for line in src.read_bytes().splitlines(keepends=True):
        body = line.rstrip(b"\r\n")
        if not body.strip():
            out.append(line)
            continue
        rec = json.loads(body)
        ratings = rec.get("manual_ratings")
        if isinstance(ratings, list):
            remapped += ratings.count(3)
            rec["manual_ratings"] = [4 if r == 3 else r for r in ratings]
        if rec.get("sora_rating") == 3:  # Command Center rating lines, if ever migrated
            rec["sora_rating"] = 4
            remapped += 1
        out.append(json.dumps(rec, separators=(", ", ": ")).encode("utf-8") + line[len(body):])
        entries += 1
    dst.write_bytes(b"".join(out))
    return entries, remapped


def main(argv: list[str]) -> int:
    src = Path(argv[0]) if argv else DEFAULT_SRC
    dst = Path(argv[1]) if len(argv) > 1 else DEFAULT_DST
    entries, remapped = migrate(src, dst)
    print(f"{entries} entries copied to {dst}; {remapped} old rating 3 remapped to 4; source untouched")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
