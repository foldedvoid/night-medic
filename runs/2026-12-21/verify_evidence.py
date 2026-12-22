#!/usr/bin/env python3
"""Verify the 2026-12-21 Night Medic evidence pack from the raw logs.

Usage: python3 verify_evidence.py [evidence_dir]
Defaults to the directory containing this script. Stdlib only, no network.
Exits non-zero if any headline claim does not reproduce from the logs.
"""
import json
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent


def load_jsonl(name):
    rows = []
    for line in (HERE / name).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def main():
    night = load_jsonl("night-shift.jsonl")
    run = load_jsonl("run.jsonl")
    summary = json.loads((HERE / "shift-summary.json").read_text(encoding="utf-8"))

    start = next(r for r in night if r["event"] == "shift.start")
    end = next(r for r in night if r["event"] == "shift.end")
    duration = parse_ts(end["ts"]) - parse_ts(start["ts"])

    # 83 rounds = 76 dispatch + 7 checkpoint; the extra round_done is "final".
    kinds = {}
    for r in night:
        if r["event"] == "omega.round_done":
            kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    rounds = kinds.get("dispatch", 0) + kinds.get("checkpoint", 0)

    resumes = [r for r in night if r["event"] == "shift.resume"]
    merged = sum(1 for r in run if r["event"] == "gate.merged")
    gate_errors = [r for r in run if r["event"] == "gate.error"]
    status = end["status"]

    print(f"shift.start   {start['ts']}  deadline {start['deadline']}")
    print(f"shift.end     {end['ts']}")
    print(f"duration      {duration} (must be >= 6h)")
    print(f"rounds        {rounds} = {kinds.get('dispatch', 0)} dispatch + "
          f"{kinds.get('checkpoint', 0)} checkpoint (+{kinds.get('final', 0)} final)")
    print(f"resumes       {len(resumes)} at rounds "
          f"{[r.get('rounds') for r in resumes]}, deadline unchanged: "
          f"{all(r['deadline'] == start['deadline'] for r in resumes)}")
    print(f"gate.merged   {merged} (independent count from run.jsonl)")
    print(f"final status  done={status['done']} failed={status['failed']} "
          f"escalated={status['escalated']} open={status['open']}")
    print(f"recorded spend CNY {status['spent']} of cap {status['cap']} "
          f"(reserve accounting; overstates actual spend)")
    for err in gate_errors:
        print(f"gate.error    {err['ts']} {err.get('branch')} {err.get('detail')} "
              f"-> merge blocked, ticket escalated (fail-closed)")

    checks = [
        ("duration >= 6h", duration.total_seconds() >= 6 * 3600),
        ("rounds == 83", rounds == 83 == summary["rounds"] == end["rounds"]),
        ("checkpoints == 7", kinds.get("checkpoint") == 7 == summary["checkpoints"]),
        ("done == 74", status["done"] == 74 == summary["done"]),
        ("merged recount == done", merged == status["done"]),
        ("failed == 6", status["failed"] == 6 == summary["failed"]),
        ("escalated == 1", status["escalated"] == 1 == summary["escalated"]),
        ("open == 12", status["open"] == 12 == summary["open"]),
        ("spent == 6.66 recorded", status["spent"] == 6.66 == summary["spent"]),
        ("3 resumes, same deadline",
         len(resumes) == 3 and all(r["deadline"] == start["deadline"] for r in resumes)),
        ("exactly 1 gate.error (NM-575 fail-closed)", len(gate_errors) == 1),
    ]
    failed = [name for name, ok in checks if not ok]
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    if failed:
        print(f"\n{len(failed)} check(s) failed")
        return 1
    print("\nAll checks passed: headline numbers reproduce from the raw logs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
