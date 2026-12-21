#!/usr/bin/env bash
# Kill-9 drill: prove Night Medic recovers from a hard-killed worker.
#
#   1. Temp git repo + one fixture ticket + a fake Tirion agent that
#      sleeps, then modifies a file.
#   2. run-loop in the background; once the ticket is claimed, kill -9
#      the whole process group (simulating power loss / OOM kill).
#   3. Manually expire the ticket lease (instead of waiting 900s).
#   4. run-loop again: it must recover the ticket, reuse the fix branch,
#      finish the fix, merge to main, and write the morning report.
#
# Prints DRILL PASS and exits 0 on success. Set NM_DRILL_KEEP=1 to keep
# the temp directory for inspection.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/night-medic-drill.XXXXXX")"
cleanup() {
    if [[ "${NM_DRILL_KEEP:-0}" == "1" ]]; then
        echo "drill dir kept at $TMP"
    else
        rm -rf "$TMP"
    fi
}
trap cleanup EXIT

REPO="$TMP/repo"
DB="$TMP/night_medic.db"
export PYTHONPATH="$ROOT"
export NM_ALLOW_NO_GATE=1        # no Sonar in the drill; tests-only merge
unset SONAR_TOKEN SONAR_PROJECT_KEY || true

fail() { echo "DRILL FAIL: $*" >&2; NM_DRILL_KEEP=1; exit 1; }

# --- temp repo with a passing test (green under pytest or unittest) ---
mkdir -p "$REPO"
cd "$REPO"
git init -q -b main 2>/dev/null || { git init -q; git symbolic-ref HEAD refs/heads/main; }
git config user.email "medic@example.invalid"
git config user.name "Night Medic Drill"
printf 'VALUE = 1\n' > app.py
cat > test_app.py <<'PY'
import unittest


class AppTests(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)
PY
git add -A
git commit -q -m "initial"

# --- fixture ticket + fake agent (sleep, then modify) ---
cat > "$TMP/issues.json" <<'JSON'
{"issues": [{"id": "DRILL-1", "title": "Drill smell", "file": "app.py",
             "line": 1, "rule": "python:S0000", "severity": "MAJOR",
             "message": "Append the fix marker."}]}
JSON
cat > "$TMP/fake_tirion.sh" <<'SH'
#!/bin/sh
# Fake headless agent: sleep (so the drill can kill us mid-run), then edit.
sleep "${FAKE_SLEEP:-1}"
printf '# fixed by drill agent\n' >> app.py
SH
chmod +x "$TMP/fake_tirion.sh"

cd "$TMP"
python3 -m night_medic.cli scout --db "$DB" --repo "$REPO" \
    --fixture "$TMP/issues.json"

ticket_field() {
    python3 - "$DB" "$1" <<'PY'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as conn:
    row = conn.execute(
        f"SELECT {sys.argv[2]} FROM tickets WHERE id = 'DRILL-1'"
    ).fetchone()
print(row[0] if row else "")
PY
}

# --- run 1: start the loop, wait for the claim, kill -9 everything ---
echo "drill: starting run-loop (will be kill -9'd mid-agent)..."
FAKE_SLEEP=60 setsid python3 -m night_medic.cli run-loop \
    --db "$DB" --repo "$REPO" --tirion-cmd "$TMP/fake_tirion.sh" \
    --max-tickets 5 --max-hours 1 --out "$TMP/report.md" \
    > "$TMP/run1.log" 2>&1 &
LOOP_PID=$!

for _ in $(seq 1 150); do
    [[ "$(ticket_field status)" == "claimed" ]] && break
    kill -0 "$LOOP_PID" 2>/dev/null || { cat "$TMP/run1.log"; fail "run-loop died before claiming"; }
    sleep 0.2
done
[[ "$(ticket_field status)" == "claimed" ]] || fail "ticket never claimed"
echo "drill: ticket claimed (attempts=$(ticket_field attempts), branch=$(ticket_field branch)); kill -9 process group $LOOP_PID"
kill -9 -- "-$LOOP_PID" 2>/dev/null || kill -9 "$LOOP_PID"
wait "$LOOP_PID" 2>/dev/null || true
[[ "$(ticket_field status)" == "claimed" ]] || fail "ticket should still be claimed after kill -9"

# --- expire the lease by hand instead of waiting out the 900s lease ---
python3 - "$DB" <<'PY'
import sqlite3, sys, time
with sqlite3.connect(sys.argv[1]) as conn:
    conn.execute(
        "UPDATE tickets SET lease_until = ? WHERE id = 'DRILL-1'",
        (time.time() - 10,),
    )
PY
echo "drill: lease expired manually; restarting run-loop..."

# --- run 2: must recover, reuse fix/DRILL-1, fix, merge, report ---
FAKE_SLEEP=1 python3 -m night_medic.cli run-loop \
    --db "$DB" --repo "$REPO" --tirion-cmd "$TMP/fake_tirion.sh" \
    --max-tickets 5 --max-hours 1 --out "$TMP/report.md" \
    > "$TMP/run2.log" 2>&1 || { cat "$TMP/run2.log"; fail "second run-loop exited non-zero"; }
cat "$TMP/run2.log"

[[ "$(ticket_field status)" == "done" ]] || fail "ticket status is $(ticket_field status), want done"
grep -q '"event": "resume.recovered"' "$TMP/logs/run.jsonl" \
    || fail "resume.recovered not in JSONL log"
grep -q 'DRILL-1' "$TMP/logs/run.jsonl" || fail "ticket missing from JSONL log"
# Capture first: `git log | grep -q` under pipefail can SIGPIPE git and
# report a merged fix as missing.
MAIN_LOG="$(git -C "$REPO" log --oneline main)"
case "$MAIN_LOG" in
    *DRILL-1*) ;;
    *) fail "fix commit not merged into main" ;;
esac
grep -q '# fixed by drill agent' "$REPO/app.py" \
    || fail "agent change missing on main"
[[ -f "$TMP/report.md" ]] || fail "morning report not written"
grep -q 'Cost: ¥' "$TMP/report.md" || fail "report lacks real cost line"

# --- optional watchdog phase: kill a sleeper, watchdog must restart it once ---
if [[ "${NM_DRILL_WATCHDOG:-1}" == "1" ]]; then
    echo "drill: watchdog phase (kill sleeper, expect one restart)..."
    WD="$TMP/watchdog"
    mkdir -p "$WD/scripts" "$WD/logs"
    cp "$ROOT/scripts/night_watchdog.sh" "$WD/scripts/night_watchdog.sh"
    cat > "$WD/scripts/night_shift.sh" <<'SH'
#!/usr/bin/env bash
echo "relaunch" >> logs/relaunches
exec sleep 300
SH
    chmod +x "$WD/scripts/night_shift.sh"
    : > "$WD/logs/relaunches"
    sleep 300 &
    SLEEPER_PID=$!
    echo "$SLEEPER_PID" > "$WD/logs/dispatch.pid"
    NM_WATCHDOG_POLL_INTERVAL=0.2 bash "$WD/scripts/night_watchdog.sh" \
        > "$WD/watchdog.log" 2>&1 &
    WD_PID=$!
    sleep 0.5
    kill -9 "$SLEEPER_PID" 2>/dev/null || true
    wait "$SLEEPER_PID" 2>/dev/null || true
    for _ in $(seq 1 100); do
        [[ -s "$WD/logs/relaunches" ]] && break
        kill -0 "$WD_PID" 2>/dev/null || { cat "$WD/watchdog.log"; fail "watchdog exited before restarting sleeper"; }
        sleep 0.1
    done
    sleep 0.6
    RELAUNCHES=$(wc -l < "$WD/logs/relaunches")
    [[ "$RELAUNCHES" -eq 1 ]] || { cat "$WD/watchdog.log"; fail "watchdog restarted sleeper $RELAUNCHES times, want 1"; }
    NEW_PID=$(cat "$WD/logs/dispatch.pid")
    [[ "$NEW_PID" != "$SLEEPER_PID" ]] && kill -0 "$NEW_PID" 2>/dev/null \
        || { cat "$WD/watchdog.log"; fail "watchdog did not relaunch sleeper"; }
    kill "$WD_PID" "$NEW_PID" 2>/dev/null || true
    echo "drill: watchdog restarted sleeper once (new pid=$NEW_PID)"
fi

echo "drill: status=$(ticket_field status) attempts=$(ticket_field attempts) cost_cny=$(ticket_field cost_cny)"
git -C "$REPO" log --oneline main | head -3
echo "DRILL PASS"
