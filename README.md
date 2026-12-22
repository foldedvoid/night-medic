# Night Medic

Night Medic is a minimal, Python stdlib-only overnight remediation loop. It pulls code-smell tickets from SonarQube Cloud (or a local fixture), claims them from a SQLite ledger with time-limited leases, asks a headless Tirion agent to fix one ticket on a `fix/<id>` git branch, runs the test suite, checks the SonarQube quality gate, merges only when everything is green, and writes a morning report.

It is built to survive the night unattended:

- **Crash recovery** - a claimed ticket whose lease expires (worker killed, power loss) is recovered on the next start: back to `open` for another attempt, or `escalated` for a human after 2 claims. The existing `fix/<id>` branch is reused, not recreated. A heartbeat renews the lease every 60s while an agent runs, so long runs are not mistaken for dead workers. `scripts/kill9_drill.sh` proves this end to end.
- **Budget circuit breaker** - agent spend is capped (`NM_BUDGET_CNY`, default ¥28). Accounting is deliberately conservative: before every agent call a flat reserve (`NM_TICKET_RESERVE_CNY`, default ¥0.50) is pre-deducted into the ticket's recorded cost and never refunded if the real call was cheaper, so recorded spend overstates true spend and the breaker trips early rather than late. Over budget, the loop stops and the ticket goes back to `open` unattempted. A set-but-invalid, zero, or negative budget variable fails closed with an error instead of silently falling back to the default. A ticket is marked `done` only after its fix actually merges through the gate; a committed-but-unmerged fix is `escalated` for a human, never silently dropped.
- **Fail-closed quality gate** - when a project key is available the gate is queried tokenless if `SONAR_TOKEN` is unset (public SonarCloud projects answer without auth); only an `OK` gate merges, and `NONE`/`UNKNOWN`/`ERROR` or network errors block. Without a token and without a project key nothing merges unless `NM_ALLOW_NO_GATE=1` explicitly opts into tests-only merging (local/drill runs).

## The 2026-12-21 night shift (WeMakeDevs Night Shift)

Night Medic ran unattended for **6h34m45s** (2026-12-21 21:30 → 2026-12-22
04:05 Asia/Shanghai). Every number below recounts from the published raw
logs — run `python3 runs/2026-12-21/verify_evidence.py` to check.

| Metric | Value |
| --- | --- |
| Omega rounds | 83 (76 dispatch + 7 checkpoint, +1 final summary) |
| Fixed and merged through the gate | 74 |
| Failed / escalated / still open | 6 / 1 / 12 |
| Dispatcher resumes (same deadline) | 3 (rounds 20, 47, 68) |
| Recorded spend | ¥6.66 of ¥18 cap (reserve accounting; agent-reported actual ¥3.21, 2 tickets unknown) |
| Quality gate | [SonarCloud dashboard](https://sonarcloud.io/dashboard?id=foldedvoid_night-medic) |
| Raw evidence | [`runs/2026-12-21/`](runs/2026-12-21/README.md) — JSONL logs, morning report, verify script, SHA256SUMS |
| Crash-recovery drill | `bash scripts/kill9_drill.sh` (controlled drill, fake agent — see evidence README) |

## Architecture

```mermaid
flowchart LR
    A[Omega dispatcher<br/>omega-agent/dispatch.ts] --> B[(SQLite ledger<br/>night_medic/ledger.py)]
    B --> C[Tirion fixer<br/>night_medic/fixer.py]
    C --> D{Tests + Sonar gate<br/>night_medic/gatekeeper.py}
    D -->|green| E[Merge to base branch]
    D -->|blocked| F[escalate / fail ticket]
    E --> G[Morning report<br/>night_medic/chronicler.py]
    F --> G
```

The gate checks the last analysis SonarQube has for the project (normally `main`), not the fix branch about to be merged; see [Known limitation](#known-limitation).

## Files

- `night_medic/ledger.py` - SQLite ticket ledger with leases, attempts, branch and per-ticket cost (`add_ticket`, `claim_next`, `renew_lease`, `recover_expired`, `release`, `add_cost`/`total_cost`, `mark_done`/`mark_failed`/`mark_escalated`, `list_tickets`).
- `night_medic/budget.py` - spend cap and per-call reserve (`cap_cny`, `ticket_reserve_cny`, `can_afford`).
- `night_medic/scout.py` - SonarQube Cloud REST issue fetch (paginated, works tokenless for public projects), or local fixture fallback when no project is given.
- `night_medic/fixer.py` - claim a ticket, budget check + pre-deduct, create/reuse `fix/<id>`, run the Tirion headless agent under a lease heartbeat, run tests, commit on success.
- `night_medic/gatekeeper.py` - run tests, query the quality gate (tokenless for public projects when `SONAR_TOKEN` is unset), merge to the base branch (`main` or `master`) only when the gate reports `OK`.
- `night_medic/chronicler.py` - write the morning report markdown (fixed/failed/escalated/outstanding, recorded cost vs budget) from the ledger.
- `night_medic/cli.py` - `scout`, `run-one`, `run-loop`, `recover`, `status`, `report` subcommands and JSONL logging to `logs/run.jsonl`.
- `tests/test_ledger.py`, `tests/test_resilience.py` - unittest coverage for the ledger, crash recovery, budget breaker, scout pagination and the fail-closed gate.
- `scripts/kill9_drill.sh` - kill -9 recovery drill in a temp repo with a fake agent.
- `.github/workflows/sonar.yml`, `sonar-project.properties` - SonarCloud scan on push to `main` and on PRs, with coverage from the test suites.
- `sample_target/` - tiny sample project with one deliberate smell (mutable default argument).
- `fixtures/issues.json` - one fixture ticket describing that smell.

## Requirements

Python 3.9+ with only the standard library. `git` must be installed for `run-one`/`run-loop`. Tests run with `pytest` if it is importable, otherwise with `python -m unittest`.

## How to run

```bash
# Run the unit tests
python3 -m unittest discover -s tests -p 'test_*.py'
python3 -m unittest discover -s sample_target -p 'test_*.py'

# Reproducible lint scan (rules configured in pyproject.toml)
ruff check .

# Prove crash recovery works
bash scripts/kill9_drill.sh

# Scout issues into the ledger (fixture when no --project; --sonar forces
# the real API, which also works without a token for public projects)
python3 -m night_medic.cli scout --db night_medic.db --project my-project

# Fix one ticket, run tests, check the gate and merge if green
TIRION_CMD="tirion --access workspace" python3 -m night_medic.cli run-one --db night_medic.db --project my-project

# Overnight loop: recover expired tickets first, then keep fixing until
# the queue empties, the budget breaker trips, or the time/ticket cap hits;
# writes the morning report when it stops
TIRION_CMD="tirion --access workspace" python3 -m night_medic.cli run-loop \
    --db night_medic.db --project my-project --max-tickets 50 --max-hours 7

# Recover lease-expired tickets by hand
python3 -m night_medic.cli recover --db night_medic.db

# Inspect the ledger (counts, spend, headroom)
python3 -m night_medic.cli status --db night_medic.db

# Write the morning report
python3 -m night_medic.cli report --db night_medic.db --out reports/morning-report.md
```

## Demo

A complete offline walkthrough in a throwaway clone (no Sonar, no model
calls, never touches your working tree):

```bash
# 1. Sandbox: clone the repo so the demo cannot dirty your checkout
rm -rf /tmp/nm-demo
git clone -q . /tmp/nm-demo/repo
cd /tmp/nm-demo/repo
git config user.email "medic@example.invalid"
git config user.name "Night Medic Demo"
export NM_ALLOW_NO_GATE=1 NM_BUDGET_CNY=28 NM_TICKET_RESERVE_CNY=0.50
unset SONAR_TOKEN SONAR_PROJECT_KEY

# 2. Seed one fixture ticket (NM-1 in sample_target/calc.py)
python3 -m night_medic.cli scout --db /tmp/nm-demo/night_medic.db \
    --repo . --fixture fixtures/issues.json
# expected: scouted 1 issue(s) from fixture, added 1 new ticket(s)

# 3. Run one pilot with a fake agent (appends a comment, runs tests, merges)
cat > /tmp/nm-demo/fake_tirion.sh <<'SH'
#!/bin/sh
printf '\n# demo fix\n' >> sample_target/calc.py
SH
chmod +x /tmp/nm-demo/fake_tirion.sh
python3 -m night_medic.cli run-one --db /tmp/nm-demo/night_medic.db \
    --repo . --tirion-cmd /tmp/nm-demo/fake_tirion.sh
# expected: ticket NM-1 fixed and merged from fix/NM-1

# 4. Crash-recovery drill: kill -9 mid-agent, expire the lease, recover and merge
bash scripts/kill9_drill.sh
# expected: recovered 1 expired ticket(s)
#           ticket DRILL-1 fixed and merged from fix/DRILL-1
#           drill: status=done attempts=2 ...
#           DRILL PASS

# 5. Read the morning report
python3 -m night_medic.cli report --db /tmp/nm-demo/night_medic.db \
    --out /tmp/nm-demo/report.md
cat /tmp/nm-demo/report.md
# expected: "# Night Medic morning report", "- Fixed: 1", "- Outstanding: 0"
```

## Environment

Every environment variable read by the code (Python CLI, shell scripts and Omega dispatcher):

| Variable | Default | Read by | Meaning |
| --- | --- | --- | --- |
| `NM_BUDGET_CNY` | `28` (Python); `18` in `scripts/night_shift.sh` if unset; config `[budget].cap_cny` | `night_medic/budget.py`, `scripts/night_shift.sh` | Total agent-spend ceiling in CNY. Set-but-invalid, zero or negative fails closed with an error. |
| `NM_BALANCE_FLOOR_CNY` | unset (disabled); persisted in `logs/balance-floor-cny.txt` by `scripts/start_shift.sh` | `omega-agent/dispatch.ts`, `scripts/start_shift.sh`, `scripts/ensure_shift.sh` | Global hard floor on the real DeepSeek account balance: dispatch stops when the balance reaches it, so a fresh per-shift ledger never resets the owner's total spend ceiling. |
| `NM_TICKET_RESERVE_CNY` | `0.50` (Python); `0.12` in `scripts/night_shift.sh` if unset; config `[budget].ticket_reserve_cny` | `night_medic/budget.py`, `scripts/night_shift.sh` | Flat base amount pre-deducted per agent call; same fail-closed parsing. Must not exceed `NM_BUDGET_CNY`. |
| `NM_RESERVE_SEVERITY_SCALE` | `1` (enabled) | `night_medic/budget.py` | Scales the reserve by ticket severity (`BLOCKER`/`CRITICAL` x2, `MAJOR` x1, `MINOR`/`INFO` x0.5); `0` disables scaling. Invalid values fail closed. |
| `NM_ALLOW_NO_GATE` | unset | `night_medic/gatekeeper.py`, `scripts/night_shift.sh`, `scripts/kill9_drill.sh`, `omega-agent/dispatch.ts` | When exactly `1`, allows tests-only merging without a Sonar gate (local/drill runs only). `scripts/night_shift.sh` defaults it to `1` until NM-108 merges. |
| `NM_SKIP_GATE_TESTS` | unset | `night_medic/gatekeeper.py`, `scripts/night_shift.sh` | When exactly `1`, gatekeeper skips re-running tests the fixer just ran in the same round. |
| `NM_AGENT_TIMEOUT_SECONDS` | `900`; config `[agent].timeout_seconds` | `night_medic/fixer.py` | Timeout for one agent run in seconds; fail-closed parsing. On timeout the agent's whole process group is killed. |
| `NM_TEST_TIMEOUT_SECONDS` | `600` | `night_medic/fixer.py` | Timeout for each test run in seconds; fail-closed parsing. |
| `NM_LOG_PATH` | `logs/run.jsonl` | `night_medic/cli.py` | JSONL run-log path (relative or absolute); parent directories are created. |
| `NM_LOG_MAX_BYTES` | `5242880` (5 MiB) | `night_medic/cli.py` | Log rotation threshold in bytes; must be a positive integer or the CLI fails closed. |
| `NM_CHECKPOINT_MINUTES` | `60`; config `[loop].checkpoint_minutes` | `night_medic/cli.py` | Interval between `run-loop` checkpoint reports; `0` disables checkpoints, negative/non-integer fails closed. |
| `NM_STOP_FILE` | `logs/STOP` | `night_medic/cli.py` | Graceful `run-loop` stop file: when it exists the loop finishes the current ticket, writes the report and exits with reason `stop_file`. |
| `NM_HOME` | `/tmp/nm-home` | `scripts/night_shift.sh` | Private `HOME` for the Tirion agent during a shift (copies provider config in, mode `700`). |
| `NM_SHIFT_HOURS` | `6.25` | `scripts/night_shift.sh` | Default `--hours` passed to `omega-agent/dispatch.ts`. |
| `NM_WATCHDOG_MAX_RESTARTS` | `60` | `scripts/night_watchdog.sh` | Maximum dispatcher restarts before the watchdog exits non-zero. |
| `NM_WATCHDOG_POLL_INTERVAL` | `60` | `scripts/night_watchdog.sh` | Seconds between watchdog liveness checks. |
| `NM_DRILL_KEEP` | unset (`0`) | `scripts/kill9_drill.sh` | When `1`, keeps the temporary drill directory for inspection. |
| `NM_DRILL_WATCHDOG` | `1` | `scripts/kill9_drill.sh` | When `0`, skips the optional watchdog-restart phase of the kill-9 drill. |

Related variables: `SONAR_TOKEN` (SonarQube Cloud token; unset means tokenless API calls for public projects), `SONAR_PROJECT_KEY` (default for `--project`), and `TIRION_CMD` (headless agent command, default `tirion`; override with `--tirion-cmd`). Without a token and without a project key, merges are blocked unless `NM_ALLOW_NO_GATE=1`.

`NM_COST_CNY=<float>` is not an input variable: the fixer parses it from agent output as a cost marker (`night_medic/fixer.py`).

### Config file

An optional `night-medic.toml` in the working directory can set the budget cap/reserve, agent timeout and checkpoint interval. It is parsed with the stdlib `tomllib` on Python 3.11+; older interpreters ignore the file gracefully and use env vars/defaults only.

```toml
[budget]
cap_cny = 28.0
ticket_reserve_cny = 0.50

[agent]
timeout_seconds = 900

[loop]
checkpoint_minutes = 60
```

Precedence is environment variable > config file > built-in default. An invalid value in the file (or a malformed file) fails closed with an error, just like an invalid env var.

No credentials are stored in this repository.

## Night-shift runbook

1. **Seed the pool** - fill the ledger with tickets before the shift (or let each Omega checkpoint re-scout):
   ```bash
   python3 -m night_medic.cli scout --db night_medic.db --project my-project
   # offline/local: --fixture fixtures/issues.json
   python3 -m night_medic.cli status --db night_medic.db
   ```
2. **Pilot** - dry-run a single ticket (or one dispatch round) with a tight cap before letting the night run unattended:
   ```bash
   TIRION_CMD="tirion --access workspace" NM_BUDGET_CNY=2 \
     python3 -m night_medic.cli run-one --db night_medic.db --repo . --project my-project
   # or a limited loop: add --max-tickets 1 --out /tmp/pilot-report.md
   # or, through Omega: dispatch.ts --hours 0.1 --once
   ```
   Confirm the ticket ends `done` (merged) or `escalated` (blocked by the gate), not stuck `claimed`.
3. **Launch** - start the shift through the wrapper so the budget/gate defaults and private `HOME` are set, then keep the watchdog beside it:
   ```bash
   bash scripts/night_shift.sh
   ```
   The wrapper exports `NM_BUDGET_CNY`, `NM_TICKET_RESERVE_CNY`, `NM_ALLOW_NO_GATE` (when unset) and `NM_HOME`, then runs `omega-agent/dispatch.ts --hours "${NM_SHIFT_HOURS:-6.5}"`.
4. **Watchdog** - restarts a dead dispatcher until the shift deadline, bounded by the restart budget `NM_WATCHDOG_MAX_RESTARTS` (default 60) and checking liveness every `NM_WATCHDOG_POLL_INTERVAL` seconds (default 60):
   ```bash
   bash scripts/night_watchdog.sh
   # progress: tail -f logs/night-shift.jsonl logs/night-watchdog.log logs/run.jsonl
   ```
   Ledger leases plus `logs/night-shift-state.json` make a restart a resume, not a redo.
5. **Morning checks** - after the deadline or budget fuse:
   ```bash
   python3 -m night_medic.cli status --db night_medic.db
   python3 -m night_medic.cli report --db night_medic.db --out reports/morning-report.md
   python3 -m night_medic.cli recover --db night_medic.db   # lease-expired leftovers
   git log --oneline -10                                   # merged fix commits
   ```
   Read the report (fixed/failed/escalated/outstanding, recorded cost vs budget) and treat `escalated` tickets as human follow-ups. The recorded cost overstates real spend (reserve pre-deducted), and the Sonar gate reflects `main`'s last analysis, so verify escalated and merged fixes against fresh CI.

### Planned start, ensure cron and persisted budget config

To reproduce an unattended shift (including a VM restart mid-shift):

- Write the planned start in `logs/shift-plan.json` (`{"startEpoch": <epoch seconds>}`). `scripts/ensure_cron.sh` runs every 5 minutes: before `startEpoch` it waits (or skips if the start is more than 7 minutes away), at the planned start it runs `scripts/start_shift.sh` once, and during the shift it delegates to `scripts/ensure_shift.sh` to relaunch a dead dispatcher or watchdog.
- Set the real-account spend floor with `NM_BALANCE_FLOOR_CNY`; `omega-agent/dispatch.ts` stops when the DeepSeek balance reaches it. The per-shift cap, reserve and balance floor are persisted by `scripts/start_shift.sh` to `logs/budget-cny.txt`, `logs/reserve-cny.txt` and `logs/balance-floor-cny.txt` (plus `logs/shift-hours.txt`), and `scripts/ensure_shift.sh` re-exports those exact values on relaunch instead of hardcoded defaults.
- For example, the 2026-12-21 shift set `NM_BALANCE_FLOOR_CNY`, wrote `logs/shift-plan.json`, and relied on the ensure cron entry calling `bash scripts/ensure_cron.sh`.

## Evidence

Every claim about a shift can be checked against its observed output; this section links the evidence paths rather than restating numbers.

**Published evidence pack (start here):**
[runs/2026-12-21/README.md](runs/2026-12-21/README.md) explains the chain;
[runs/2026-12-21/night-shift.jsonl](runs/2026-12-21/night-shift.jsonl) and
[runs/2026-12-21/run.jsonl](runs/2026-12-21/run.jsonl) are the raw logs,
[runs/2026-12-21/shift-summary.json](runs/2026-12-21/shift-summary.json) the
end-of-shift summary,
[runs/2026-12-21/morning-report.md](runs/2026-12-21/morning-report.md) the
morning report, and
[runs/2026-12-21/verify_evidence.py](runs/2026-12-21/verify_evidence.py)
recounts duration, rounds and merges from the logs
(`sha256sum -c runs/2026-12-21/SHA256SUMS` checks the pack is unaltered).
The pack is a whitelist copy: the working `logs/` and `reports/` directories
below are gitignored local originals (they also hold config, databases and
per-agent transcripts, which are not published). Two redactions were made in
the published copies — account-balance values and one local home path — and
are listed in the pack README.

Local originals (present after a shift runs on your machine):

- [logs/run.jsonl](logs/run.jsonl) - JSONL run log of fixer/scout/report events and per-ticket outcomes.
- [logs/night-shift.jsonl](logs/night-shift.jsonl) - JSONL dispatcher log of Omega rounds, status and stop causes.
- [logs/night-shift-state.json](logs/night-shift-state.json) - Restart/resume state (deadline, rounds, usage).
- [logs/shift-summary.json](logs/shift-summary.json) - Summary written when a shift ends.
- [reports/morning-report.md](reports/morning-report.md) - Human-readable morning report (fixed/failed/escalated/outstanding, recorded cost vs budget).
- [reports/morning-report.json](reports/morning-report.json) - Machine-readable version of the same morning report.

## Known limitation

The quality gate is **not yet a closed loop**. `gatekeeper` queries SonarQube's
`project_status` (tokenless for public projects when `SONAR_TOKEN` is unset),
which reports the gate of the last analysis SonarQube has for
the project — the historical state of `main` as of the last CI scan — not the
fix branch about to be merged. So a stale `OK` can let a regression through,
and a stale `ERROR` can block (and escalate) a good fix. The local test suite
does run against the fix branch before merging; the Sonar side does not.

Closing the loop requires pushing the fix so CI (`.github/workflows/sonar.yml`)
runs a fresh scan, then polling for that new analysis and only then merging.
That push-and-rescan step is not implemented yet; until it is, treat the gate
as a fail-closed sanity check on `main`'s last known state, not as proof the
fix itself passes Sonar.

Fail-closed in practice (2026-12-21 shift): ticket NM-575's fix passed the
local test suite and was committed on `fix/NM-575`, but the gate query itself
failed with `IncompleteRead(931 bytes read)`. The merge was blocked
(`gate.error` → `run_one.gate_rejected`, reason `gate_error`) and the ticket
was escalated for a human instead of merging on an unreadable gate — the
shift's single escalation. The event chain is in
[runs/2026-12-21/run.jsonl](runs/2026-12-21/run.jsonl) at
`2026-12-21T17:03:48+00:00`.

## Tools used

Who did what, honestly:

| Tool | Role in this project |
| --- | --- |
| **Tirion** | Primary builder: wrote and repaired the codebase in interactive sessions, and ran headless as the per-ticket fixer during the night shift (`night_medic/fixer.py` invokes it). |
| **Omega** | Night-shift scheduler: dispatched rounds, checkpoints and the final summary (`omega-agent/dispatch.ts`). It never merges code. |
| **SonarQube Cloud** | Source of the ticket pool (code-smell issues) and the fail-closed quality gate checked before every merge; CI rescans `main` on push. |
| **DeepSeek** | Model behind the Omega dispatcher and the Tirion fixer agents during the shift; spend capped by the budget breaker. |
| **Other AI assistants** | Design review, failure analysis and submission-evidence preparation only (human-directed). They did not run the night shift or merge code. |
| **Human** | Set the budget/deadline, approved the launch, reviewed escalations and the morning report. No human input during the 6h34m shift itself. |

- **Tirion** builds the project and runs the headless agent loop that fixes one ticket at a time (`night_medic/fixer.py`).
- **Omega** schedules the night shift round by round (`omega-agent/dispatch.ts`, DeepSeek via `omega-core`) rather than merely "running agents". Each round Omega receives a deterministic order (`omega-agent/orders.ts`) and acts from tool evidence: a checkpoint round (`night_medic_checkpoint`) recovers expired leases, re-scouts SonarQube, snapshots status and refreshes the morning report; a dispatch round calls `night_medic_run_one` exactly once; final rounds summarize from tool evidence. Checkpoints run at shift start, roughly hourly (55 minutes), and when the queue looks empty. When the queue drains with failures, Omega can issue one bounded retry round per shift (`night_medic_retry_failed`); when the seeded queue drains before the deadline it can run `scripts/findings.py` up to three times to turn real findings (uncovered lines, TODO/FIXME markers, missing docstrings) into fresh NM-2xx tickets instead of inventing work. Deterministic guardrails in `dispatch.ts` enforce only the deadline, budget cap, stop file, progress/stall detection and restart resume; Omega never merges code - merges happen only inside `run_one` behind tests + gate.
- **Watchdog** (`scripts/night_watchdog.sh`) restarts a dead dispatcher until the shift deadline, bounded by `NM_WATCHDOG_MAX_RESTARTS` (default 60) and polling every `NM_WATCHDOG_POLL_INTERVAL` seconds (default 60). State in `logs/night-shift-state.json` (deadline, startedAt, rounds, checkpoints, retry/findings usage) plus ledger leases make a restart a resume, not a redo; an already-ended shift exits immediately.
- **Budget accounting with reserve** - before every agent call the ledger checks `NM_BUDGET_CNY` and pre-deducts the per-call reserve (`NM_TICKET_RESERVE_CNY`, optionally severity-scaled via `NM_RESERVE_SEVERITY_SCALE`) into the ticket's recorded cost; the reserve is never refunded if actual spend is lower, so recorded cost overstates real spend and the breaker trips early rather than late. Set-but-invalid, zero or negative budget/reserve values fail closed.
- **DeepSeek** powers the Omega dispatcher and the Tirion agents.

### Reading `logs/night-shift.jsonl`

This log is JSON Lines: one JSON object per line with `ts`, `event` and event-specific fields. Read it by event: `shift.start` / `shift.resume` carry `deadline`, `rounds` and `gateMode`; `omega.round_done` records each round's `kind` (`checkpoint`, `dispatch`, `retry`, `final`), `round`, `seconds`, `runId` and a truncated `summary`; `shift.status` and `shift.progress` show before/after ledger counts and recorded spend. Stop causes are explicit: `shift.deadline`, `shift.budget_exhausted`, `shift.stop_file`, `shift.queue_drained`, `shift.stalled_stop`, `shift.dirty_tree_wait`, `shift.gate_mode`, `shift.findings` / `shift.findings_failed`, and `shift.end` (with final status), plus `shift.fatal` on an unhandled error. For example, `tail -f logs/night-shift.jsonl` follows the shift live and `jq -r 'select(.event=="omega.round_done" or .event=="shift.end")' logs/night-shift.jsonl` summarizes rounds and the ending; `logs/night-shift-stdout.log`, `logs/night-watchdog.log` and `logs/shift-summary.json` sit beside it.

Honest limitations: Omega's in-process memory and learning are process-local and reset on watchdog resume (captured lessons stay unpromoted candidates), the watchdog restores a dead dispatcher but cannot repair a hung live one, the dispatcher never bypasses the deterministic deadline/budget guardrails, and the Sonar gate still reflects `main`'s last analysis (see [Known limitation](#known-limitation)).
