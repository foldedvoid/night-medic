#!/usr/bin/env bash
# Launch the Night Medic shift: Omega dispatch (DeepSeek) -> Tirion fixes.
# Budget: NM_BUDGET_CNY (default 18) hard cap in the shift ledger (reserve
# pre-deducted per agent call), plus NM_BALANCE_FLOOR_CNY anchored to the
# real DeepSeek balance so a fresh ledger never resets the global ceiling.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Preflight: fail fast before taking the dispatcher lock or spending budget.
python3 -m compileall -q "$ROOT/night_medic" || {
  echo "preflight: python compileall failed" >&2
  exit 1
}
if [[ -d "$ROOT/omega-agent/node_modules" ]]; then
  (cd "$ROOT/omega-agent" && ./node_modules/.bin/tsc --noEmit) || {
    echo "preflight: omega-agent typecheck failed" >&2
    exit 1
  }
fi
WITH_DEEPSEEK="$ROOT/../with-deepseek.py"
if [[ ! -f "$WITH_DEEPSEEK" ]]; then
  echo "preflight: missing with-deepseek.py at $WITH_DEEPSEEK" >&2
  exit 1
fi
cd "$ROOT/omega-agent"
# Single-dispatcher lock: watchdog + ensure + systemd can race relaunches;
# two dispatchers sharing one git tree corrupt each other's rounds.
exec 9>"$ROOT/logs/dispatch.lock"
if ! flock -n 9; then echo "dispatcher already running (lock held), exit"; exit 0; fi

# Tirion refuses to keep session files under a group-writable home; give it
# a private HOME with only its (secret-free) provider config copied in.
export NM_HOME="${NM_HOME:-/tmp/nm-home}"
mkdir -p "$NM_HOME/.tirion/config"
chmod 700 "$NM_HOME"
if [[ -f /home/hatch/.tirion/config/user-settings.toml && ! -f "$NM_HOME/.tirion/config/user-settings.toml" ]]; then
  cp /home/hatch/.tirion/config/user-settings.toml "$NM_HOME/.tirion/config/"
fi
export HOME="$NM_HOME"
export PATH="/home/hatch/.local/bin:$PATH"
export TIRION_CMD="tirion --access workspace --build-provider-profile deepseek --build-base-model deepseek-v4-flash --reasoning-effort low"
export NM_BUDGET_CNY="${NM_BUDGET_CNY:-18}"
export NM_TICKET_RESERVE_CNY="${NM_TICKET_RESERVE_CNY:-0.12}"
# Tokenless Sonar gate is proven (NM-108 merged); do not bypass it.
# Gate re-runs the full suite (real verification work per round, no
# sleep-padding): NM_SKIP_GATE_TESTS defaults off.
export NM_AGENT_TIMEOUT_SECONDS="${NM_AGENT_TIMEOUT_SECONDS:-360}"
export NM_SKIP_GATE_TESTS="${NM_SKIP_GATE_TESTS:-0}"
export NM_ALLOW_NO_GATE="${NM_ALLOW_NO_GATE:-0}"

exec python3 "$WITH_DEEPSEEK" \
  ./node_modules/.bin/tsx dispatch.ts --hours "${NM_SHIFT_HOURS:-6.5}" "$@"
