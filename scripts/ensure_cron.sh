#!/usr/bin/env bash
# Entry point for the every-5-minutes ensure cron.
# - Before the planned start (logs/shift-plan.json startEpoch): wait for it
#   (cron may fire a few minutes early), then start the shift once.
# - During the shift: delegate to ensure_shift.sh (relaunch if dead).
# - After the window: ensure_shift.sh skips; the cron removes itself.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"; mkdir -p logs
exec 9>"logs/ensure-cron.lock"
flock -n 9 || { echo "ensure_cron: another run in progress, skip"; exit 0; }
read -r START_EPOCH ACTION <<EOF
$(python3 - <<'PY'
import json, os, time
now = time.time()
try:
    start = float(json.load(open("logs/shift-plan.json"))["startEpoch"])
except Exception:
    start = 0
try:
    state_exists = not json.load(open("logs/night-shift-state.json")).get("ended")
except Exception:
    state_exists = os.path.exists("logs/night-shift-state.json")
if start and now < start:
    action = "wait" if start - now <= 420 else "early"
elif start and not state_exists and now <= start + 3600:
    action = "start"
else:
    action = "ensure"
print(int(start), action)
PY
)
EOF
case "$ACTION" in
  early) echo "ensure_cron: planned start not reached, skip"; exit 0 ;;
  wait)
    WAIT=$((START_EPOCH - $(date +%s)))
    [[ "$WAIT" -gt 0 ]] && sleep "$WAIT"
    ACTION=start ;;
esac
if [[ "$ACTION" == "start" ]]; then
  echo "ensure_cron: starting planned shift"
  bash scripts/start_shift.sh
else
  bash scripts/ensure_shift.sh
  tail -1 logs/night-ensure.log 2>/dev/null || true
fi
