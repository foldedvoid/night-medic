# Night Medic

Night Medic is a minimal, Python stdlib-only overnight remediation loop. It pulls code-smell tickets from SonarQube Cloud (or a local fixture), claims them from a SQLite ledger with time-limited leases, asks a headless Tirion agent to fix one ticket on a `fix/<id>` git branch, runs the test suite, checks the SonarQube quality gate, merges only when everything is green, and writes a morning report.

It is built to survive the night unattended:

- **Crash recovery** - a claimed ticket whose lease expires (worker killed, power loss) is recovered on the next start: back to `open` for another attempt, or `escalated` for a human after 2 claims. The existing `fix/<id>` branch is reused, not recreated. A heartbeat renews the lease every 60s while an agent runs, so long runs are not mistaken for dead workers. `scripts/kill9_drill.sh` proves this end to end.
- **Budget circuit breaker** - agent spend is capped (`NM_BUDGET_CNY`, default ¥28). Accounting is deliberately conservative: before every agent call a flat reserve (`NM_TICKET_RESERVE_CNY`, default ¥0.50) is pre-deducted into the ticket's recorded cost and never refunded if the real call was cheaper, so recorded spend overstates true spend and the breaker trips early rather than late. Over budget, the loop stops and the ticket goes back to `open` unattempted. A set-but-invalid, zero, or negative budget variable fails closed with an error instead of silently falling back to the default. A ticket is marked `done` only after its fix actually merges through the gate; a committed-but-unmerged fix is `escalated` for a human, never silently dropped.
- **Fail-closed quality gate** - without `SONAR_TOKEN` nothing merges unless `NM_ALLOW_NO_GATE=1` explicitly opts into tests-only merging (local/drill runs). With a token, only an `OK` gate merges; `NONE`/`UNKNOWN` are polled to timeout and still block.

## Files

- `night_medic/ledger.py` - SQLite ticket ledger with leases, attempts, branch and per-ticket cost (`add_ticket`, `claim_next`, `renew_lease`, `recover_expired`, `release`, `add_cost`/`total_cost`, `mark_done`/`mark_failed`/`mark_escalated`, `list_tickets`).
- `night_medic/budget.py` - spend cap and per-call reserve (`cap_cny`, `ticket_reserve_cny`, `can_afford`).
- `night_medic/scout.py` - SonarQube Cloud REST issue fetch (paginated, works tokenless for public projects), or local fixture fallback when no project is given.
- `night_medic/fixer.py` - claim a ticket, budget check + pre-deduct, create/reuse `fix/<id>`, run the Tirion headless agent under a lease heartbeat, run tests, commit on success.
- `night_medic/gatekeeper.py` - run tests, poll the quality gate when `SONAR_TOKEN` is set, merge to the base branch (`main` or `master`) only when green.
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

# Recover lease-expired tickets by hand / inspect the ledger
python3 -m night_medic.cli recover --db night_medic.db
python3 -m night_medic.cli status --db night_medic.db

# Write the morning report
python3 -m night_medic.cli report --db night_medic.db --out reports/morning-report.md
```

## Environment

- `SONAR_TOKEN` - SonarQube Cloud token. When unset, `scout --project ...` still queries the API without an `Authorization` header (public projects), and the quality gate blocks merges unless `NM_ALLOW_NO_GATE=1`.
- `SONAR_PROJECT_KEY` - default for the `--project` option.
- `NM_ALLOW_NO_GATE=1` - opt into tests-only merging without a Sonar gate (local/drill runs only).
- `NM_BUDGET_CNY` - total agent-spend ceiling in CNY (default `28`; invalid/zero/negative values are a hard error, not a silent default).
- `NM_TICKET_RESERVE_CNY` - flat amount pre-deducted per agent call (default `0.50`, same fail-closed parsing); see the budget note above.
- `TIRION_CMD` - command used to launch the headless agent (default `tirion`); Night Medic appends `--prompt <issue description>`. Override with `--tirion-cmd`.

No credentials are stored in this repository.

## Known limitation

The quality gate is **not yet a closed loop**. `gatekeeper` queries SonarQube's
`project_status`, which reports the gate of the last analysis SonarQube has for
the project — the historical state of `main` as of the last CI scan — not the
fix branch about to be merged. So a stale `OK` can let a regression through,
and a stale `ERROR` can block (and escalate) a good fix. The local test suite
does run against the fix branch before merging; the Sonar side does not.

Closing the loop requires pushing the fix so CI (`.github/workflows/sonar.yml`)
runs a fresh scan, then polling for that new analysis and only then merging.
That push-and-rescan step is not implemented yet; until it is, treat the gate
as a fail-closed sanity check on `main`'s last known state, not as proof the
fix itself passes Sonar.

## Tools used

- **Tirion** builds the project and the headless agent loop.
- **Omega** runs agents.
- **DeepSeek** model powers the agents.
