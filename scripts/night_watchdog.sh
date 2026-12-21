#!/usr/bin/env bash
# Watchdog: restart the Omega dispatcher if it dies (kill -9, crash, OOM)
# before the shift deadline. Ledger leases + dispatch state make restart a
# resume, not a redo. Bounded restarts; exits after the deadline.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p logs
STATE="logs/night-shift-state.json"
LOG="logs/night-watchdog.log"
MAX_RESTARTS="${NM_WATCHDOG_MAX_RESTARTS:-60}"
POLL_INTERVAL="${NM_WATCHDOG_POLL_INTERVAL:-60}"
restarts=0

stamp() { date -u +%FT%TZ; }
rotate_if_large() {
  local file="$1"
  local limit="${2:-5242880}"
  if [[ -f "$file" ]]; then
    local size
    size=$(wc -c < "$file")
    if (( size > limit )); then
      mv -f "$file" "$file.1"
    fi
  fi
}
deadline_epoch() {
  python3 - "$STATE" <<'PY' 2>/dev/null || echo 0
import json, sys
from datetime import datetime
try:
    s = json.load(open(sys.argv[1]))
    print(int(datetime.fromisoformat(s["deadline"].replace("Z", "+00:00")).timestamp()))
except Exception:
    print(0)
PY
}

# Rotate the watchdog log at start if it exceeds 1MB.
rotate_if_large "$LOG" 1048576
echo "$(stamp) watchdog start pid=$$" >> "$LOG"
while true; do
  rotate_if_large "$LOG"
  rotate_if_large "logs/night-shift-stdout.log"
  now=$(date +%s)
  deadline=$(deadline_epoch)
  if [[ "$deadline" -gt 0 && "$now" -ge "$deadline" ]]; then
    echo "$(stamp) watchdog exit: deadline passed" >> "$LOG"
    exit 0
  fi
  pid=""
  [[ -f logs/dispatch.pid ]] && pid=$(cat logs/dispatch.pid)
  if [[ -z "$pid" ]] || ! kill -0 "$pid" 2>/dev/null; then
    if [[ "$restarts" -ge "$MAX_RESTARTS" ]]; then
      echo "$(stamp) watchdog exit: restart budget exhausted ($restarts)" >> "$LOG"
      exit 1
    fi
    restarts=$((restarts + 1))
    echo "$(stamp) dispatcher not running (pid=${pid:-none}); restart #$restarts" >> "$LOG"
    nohup bash scripts/night_shift.sh >> logs/night-shift-stdout.log 2>&1 &
    echo $! > logs/dispatch.pid
    echo "$(stamp) dispatcher relaunched pid=$(cat logs/dispatch.pid)" >> "$LOG"
  fi
  sleep "$POLL_INTERVAL"
done
