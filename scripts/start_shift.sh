#!/usr/bin/env bash
# Start a fresh shift (archives previous logs/state, writes window marker).
# Budget config is persisted to logs/*-cny.txt so ensure/watchdog relaunches
# reuse exactly this shift's cap/reserve/balance-floor instead of any
# hardcoded default (the old ensure hardcoded NM_BUDGET_CNY=28 and silently
# overrode the start parameters after a VM restart).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"; mkdir -p logs
git checkout main >/dev/null 2>&1 || true
[[ -z "$(git status --porcelain)" ]] || { echo "dirty tree, abort"; exit 1; }
TS=$(date +%Y%m%d-%H%M%S)
for f in night-shift.jsonl night-shift-state.json night-watchdog.log run.jsonl night-shift-stdout.log night-watchdog-stdout.log shift-summary.json; do
  [[ -f "logs/$f" ]] && mv "logs/$f" "logs/archive-$TS-$f"
done
export NM_SHIFT_HOURS="${NM_SHIFT_HOURS:-$(cat logs/shift-hours.txt 2>/dev/null || echo 6.5)}"
export NM_TICKET_RESERVE_CNY="${NM_TICKET_RESERVE_CNY:-$(cat logs/reserve-cny.txt 2>/dev/null || echo 0.12)}"
export NM_BUDGET_CNY="${NM_BUDGET_CNY:-$(cat logs/budget-cny.txt 2>/dev/null || echo 18)}"
export NM_BALANCE_FLOOR_CNY="${NM_BALANCE_FLOOR_CNY:-$(cat logs/balance-floor-cny.txt 2>/dev/null || echo '')}"
echo "$NM_SHIFT_HOURS" > logs/shift-hours.txt
echo "$NM_TICKET_RESERVE_CNY" > logs/reserve-cny.txt
echo "$NM_BUDGET_CNY" > logs/budget-cny.txt
[[ -n "$NM_BALANCE_FLOOR_CNY" ]] && echo "$NM_BALANCE_FLOOR_CNY" > logs/balance-floor-cny.txt
NM_SHIFT_HOURS="$NM_SHIFT_HOURS" python3 - <<'PY'
import json, os, time
now = time.time()
hours = float(os.environ["NM_SHIFT_HOURS"])
# Ensure window outlives the dispatcher deadline by 1h so a late relaunch
# can still write the final summary instead of being skipped.
json.dump({"startEpoch": now, "endEpoch": now + (hours + 1.0) * 3600},
          open("logs/shift-window.json", "w"))
PY
nohup bash scripts/night_shift.sh >> logs/night-shift-stdout.log 2>&1 &
echo $! > logs/dispatch.pid
nohup bash scripts/night_watchdog.sh >> logs/night-watchdog-stdout.log 2>&1 &
echo $! > logs/watchdog.pid
echo "shift started dispatch=$(cat logs/dispatch.pid) watchdog=$(cat logs/watchdog.pid) hours=$NM_SHIFT_HOURS reserve=$NM_TICKET_RESERVE_CNY cap=$NM_BUDGET_CNY balance_floor=${NM_BALANCE_FLOOR_CNY:-none}"
