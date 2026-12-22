# Evidence pack — unattended night shift, 2026-12-21

Raw evidence for the Night Medic night shift that ran unattended from
**2026-12-21 21:30 to 2026-12-22 04:05 (Asia/Shanghai)**
(`2026-12-21T13:30:20Z` → `2026-12-21T20:05:06Z`, 6h34m45s), for the
WeMakeDevs Night Shift hackathon.

Headline result: **83 Omega rounds (76 dispatch + 7 checkpoint), 74 tickets
fixed and merged through the SonarQube quality gate, 6 failed, 1 escalated,
12 still open, ¥6.66 recorded spend against a ¥18 cap** (reserve accounting —
recorded spend deliberately overstates actual spend; agent-reported actual
was ¥3.21 with 2 tickets unknown, see `morning-report.md`).

## Verify it yourself (30 seconds, stdlib only)

```bash
python3 verify_evidence.py     # recounts everything below from the raw logs
sha256sum -c SHA256SUMS        # files unchanged since publication
```

## Files

| File | What it proves |
| --- | --- |
| `night-shift.jsonl` | Omega dispatcher log: `shift.start`/`shift.end` timestamps (≥6h unattended), 83 rounds, 3 `shift.resume` events (rounds 20/47/68) with the deadline unchanged, final status counts. |
| `run.jsonl` | Per-ticket fixer/gate log. Independently recount 74 `gate.merged` events, and see NM-575 blocked: `gate.error` `IncompleteRead(931 bytes read)` → `run_one.gate_rejected` → escalated, not merged (fail-closed). |
| `shift-summary.json` | Machine summary written at shift end (rounds, done/failed/escalated/open, recorded spend vs cap). |
| `night-shift-state.json` | Resume state persisted across restarts (startedAt, deadline, rounds, checkpoints, `ended: true`). |
| `morning-report.md` / `morning-report.json` | Human/machine morning report generated at shift end, including the imperfect numbers (failed 6, escalated 1, open 12). |
| `verify_evidence.py` | Recounts duration, rounds, merges and status from the two JSONL logs and cross-checks them against `shift-summary.json`. |
| `SHA256SUMS` | SHA-256 of every file above. Proves the pack was not altered after publication; it does not by itself prove when the logs were generated — cross-check timestamps against the GitHub merge commits and the SonarCloud analysis history. |

## Redactions (complete list)

The working `logs/` and `reports/` directories are gitignored and are **not**
published wholesale (they contain local config, databases and per-agent
transcripts). This pack is a whitelist copy with exactly two redactions:

1. `night-shift.jsonl`: in the 86 `shift.balance` events, the
   `balanceCny`/`floorCny` values (private account balance) are replaced with
   `[redacted: account balance]`. Timestamps and event structure are untouched.
2. `run.jsonl`: one local `/home/<user>` path is replaced with
   `/home/[redacted]`.

No API keys, tokens, passwords or proxy credentials were present in these
files (scanned before publication); nothing else was removed or edited.
Event counts: `night-shift.jsonl` 350 lines, `run.jsonl` 1062 lines.

## Honest caveats

- The 3 `shift.resume` events prove the dispatcher restarted and resumed
  against the same deadline without redoing finished work; they do not by
  themselves prove each restart was a kill -9 / power loss. The reproducible
  crash-recovery test is `scripts/kill9_drill.sh` in the repo root (a
  controlled drill with a fake agent and a manually expired lease — labelled
  as such, not a recording of the real night).
- The quality gate checks the last SonarQube analysis of `main`, not a fresh
  scan of each fix branch — see "Known limitation" in the repo README.
  NM-575 above is the fail-closed behaviour working as designed when the
  gate could not be read at all.
- ¥6.66 is recorded (reserve) spend, not the amount actually charged.
