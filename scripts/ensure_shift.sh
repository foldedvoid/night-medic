#!/usr/bin/env bash
# Cron-driven ensure: relaunch dispatcher+watchdog if shift window is active
# but processes died (survives VM/agent restart, unlike a lone watchdog).
# Budget config comes from the persisted logs/*-cny.txt written by
# start_shift.sh -- never hardcode a cap here.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"; mkdir -p logs
LOG="logs/night-ensure.log"
stamp() { date -u +%FT%TZ; }
# Active window marker written at shift start: logs/shift-window.json {startEpoch,endEpoch}
python3 - <<'PY' || { echo "$(stamp) ensure: no active window or ended, skip" >> "$LOG"; exit 0; }
import json as _j
try:
    if _j.load(open("logs/night-shift-state.json")).get("ended"): raise SystemExit(1)
except SystemExit: raise
except Exception: pass
import json, time, sys
try:
    w = json.load(open("logs/shift-window.json"))
    now = time.time()
    sys.exit(0 if w["startEpoch"] - 900 <= now <= w["endEpoch"] else 1)
except Exception:
    sys.exit(1)
PY
export NM_SHIFT_HOURS="$(cat logs/shift-hours.txt 2>/dev/null || echo 6.5)"
export NM_TICKET_RESERVE_CNY="$(cat logs/reserve-cny.txt 2>/dev/null || echo 0.12)"
export NM_BUDGET_CNY="$(cat logs/budget-cny.txt 2>/dev/null || echo 18)"
export NM_BALANCE_FLOOR_CNY="$(cat logs/balance-floor-cny.txt 2>/dev/null || echo '')"
alive() { [[ -f "$1" ]] && kill -0 "$(cat "$1")" 2>/dev/null; }
# VM suspend/reboot kills nohup children. A systemd unit was tried
# (scripts/night-medic.service) but the egress proxy credentials are
# session-bound: a boot-started dispatcher gets fetch-failed on every
# model call. Recovery is therefore this ensure cron relaunching with
# setsid + the cron session's fresh proxy env; short lease + stale-branch
# sync + dirty auto-stash in fixer.py make each relaunch productive.
if ! alive logs/dispatch.pid; then
  echo "$(stamp) ensure: dispatcher dead, relaunch (setsid)" >> "$LOG"
  setsid nohup bash scripts/night_shift.sh >> logs/night-shift-stdout.log 2>&1 < /dev/null &
  echo $! > logs/dispatch.pid
fi
if ! alive logs/watchdog.pid; then
  echo "$(stamp) ensure: watchdog dead, relaunch (setsid)" >> "$LOG"
  setsid nohup bash scripts/night_watchdog.sh >> logs/night-watchdog-stdout.log 2>&1 < /dev/null &
  echo $! > logs/watchdog.pid
fi
echo "$(stamp) ensure: ok dispatch=$(cat logs/dispatch.pid 2>/dev/null) watchdog=$(cat logs/watchdog.pid 2>/dev/null) cap=$NM_BUDGET_CNY reserve=$NM_TICKET_RESERVE_CNY" >> "$LOG"
