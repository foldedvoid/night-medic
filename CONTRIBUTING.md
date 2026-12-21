# Contributing to Night Medic

Thanks for helping improve Night Medic. This project is Python 3.9+ with only
the standard library; `git` is required for `run-one`/`run-loop`.

## Development setup

No virtualenv or third-party packages are required:

```bash
git clone <repo-url>
cd night-medic
python3 --version   # 3.9 or newer
```

Optional: create a virtualenv if you want to run `pytest`; otherwise use the
stdlib `unittest` runner. An optional `night-medic.toml` in the working
directory can set the budget cap/reserve, agent timeout and checkpoint
interval (see the README for its keys and precedence).

## Quickstart verification

Before opening a pull request, run the test suite and the crash-recovery
drill:

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
bash scripts/kill9_drill.sh
```

## Test commands

Run both suites before opening a pull request:

```bash
# Main test suite
python3 -m unittest discover -s tests -p 'test_*.py'

# Sample target suite
python3 -m unittest discover -s sample_target -p 'test_*.py'
```

Optional end-to-end crash-recovery drill (uses a temporary repo):

```bash
bash scripts/kill9_drill.sh
```

## Ticket conventions

- Ticket ids look like `NM-123` (see `fixtures/issues.json` for an example).
- Each ticket is fixed on a `fix/<id>` branch (for example `fix/NM-160`);
  never commit fixes directly to `main`/`master`.
- Keep changes minimal and safe, and do not weaken, delete or skip existing
  tests. Add or adjust tests to prove the fix.
- Night Medic commits for the agent; do not touch `logs/`, `*.db` files or
  `reports/` when working a ticket.
- A ticket merges only through the fail-closed quality gate; unmerged fixes are
  escalated for human follow-up.
- Reference the ticket id in commits and pull request titles.

## Issue templates

Please use the issue templates in `.github/ISSUE_TEMPLATE/` when reporting a
bug or requesting a feature.
