"""Claim a ticket, run a headless Tirion agent, test and commit on success.

Resilience notes:
- An existing ``fix/<id>`` branch (left by a crashed earlier attempt) is
  checked out and reused instead of failing on ``checkout -b``; if it
  already carries a commit and the agent adds nothing, that commit counts.
- Before the agent is invoked the budget circuit breaker is checked; the
  flat reserve is pre-deducted into the ticket's cost (see ``budget.py``)
  only after the fix branch is checked out, so a checkout failure costs
  nothing.  Over budget, the ticket goes back to ``open`` untouched.
- Committing does NOT mark the ticket ``done``: it stays ``claimed`` until
  the caller (``cli._run_one``) merges through the quality gate, which is
  what marks it ``done`` (gate failure escalates it instead).  Marking done
  at commit time would lose the ticket if the merge never lands.
- A heartbeat thread renews the ticket lease every 60s while work is in
  flight, so a long agent run is not mistaken for a dead worker.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path

from . import budget, ledger

DEFAULT_LEASE_SECONDS = 900.0
DEFAULT_HEARTBEAT_SECONDS = 60.0


def run(cmd, cwd, timeout=None):
    return subprocess.run(
        cmd, cwd=str(cwd), text=True, capture_output=True, timeout=timeout
    )


def git(repo_dir, *args):
    return run(["git", *args], repo_dir)


def run_tests(repo_dir=".", timeout=600):
    """Run pytest when importable, otherwise unittest discovery per test root."""
    repo = Path(repo_dir)
    if importlib.util.find_spec("pytest") is not None:
        proc = run([sys.executable, "-m", "pytest", "-q"], repo, timeout=timeout)
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    roots = sorted({
        path.parent.relative_to(repo)
        for path in repo.rglob("test_*.py")
        if not any(part.startswith(".") for part in path.relative_to(repo).parts)
    })
    if not roots:
        return 0, "no tests found"
    outputs = []
    for root in roots:
        proc = run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(root), "-p", "test_*.py"],
            repo,
            timeout=timeout,
        )
        outputs.append(f"[{root}] rc={proc.returncode}\n{proc.stdout}{proc.stderr}")
        if proc.returncode != 0:
            return proc.returncode, "\n".join(outputs).strip()
    return 0, "\n".join(outputs).strip()


def branch_name(ticket_id):
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(ticket_id)).strip("-.")
    return f"fix/{slug or 'ticket'}"


def build_prompt(ticket):
    location = f"{ticket.get('file', '')}:{ticket.get('line', 0)}" if ticket.get("file") else "unknown file"
    return (
        "Fix the following SonarQube issue in this repository. Make the smallest "
        "safe change, keep the tests passing, and do not run git commit "
        "(Night Medic commits for you).\n\n"
        f"Ticket: {ticket['id']}\n"
        f"Title: {ticket['title']}\n"
        f"Location: {location}\n"
        f"Rule: {ticket.get('rule') or 'n/a'}\n"
        f"Message: {ticket.get('message') or ticket['title']}\n"
    )


def invoke_agent(ticket, repo_dir=".", tirion_cmd=None, timeout=900):
    raw = tirion_cmd or os.environ.get("TIRION_CMD", "tirion")
    cmd = shlex.split(raw) + ["--prompt", build_prompt(ticket)]
    return run(cmd, repo_dir, timeout=timeout)


def _current_branch(repo_dir):
    proc = git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD")
    name = proc.stdout.strip()
    return name if proc.returncode == 0 and name and name != "HEAD" else None


def _default_base(repo_dir):
    for candidate in ("main", "master"):
        if _branch_exists(repo_dir, candidate):
            return candidate
    return None


def _branch_exists(repo_dir, branch):
    proc = git(repo_dir, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
    return proc.returncode == 0


def _checkout_fix_branch(repo_dir, branch):
    """Check out the fix branch, reusing it if a prior attempt created it."""
    if _branch_exists(repo_dir, branch):
        return git(repo_dir, "checkout", branch), True
    return git(repo_dir, "checkout", "-b", branch), False


def _commits_ahead(repo_dir, base, branch):
    if not base or base == branch:
        return 0
    proc = git(repo_dir, "rev-list", "--count", f"{base}..{branch}")
    try:
        return int(proc.stdout.strip()) if proc.returncode == 0 else 0
    except ValueError:
        return 0


class _Heartbeat:
    """Renew a ticket's lease in the background while the agent runs."""

    def __init__(self, db_path, ticket_id, lease_seconds, interval):
        self._db_path = db_path
        self._ticket_id = ticket_id
        self._lease_seconds = lease_seconds
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._loop, name=f"nm-heartbeat-{ticket_id}", daemon=True
        )

    def _loop(self):
        while not self._stop.wait(self._interval):
            try:
                ledger.renew_lease(self._db_path, self._ticket_id, self._lease_seconds)
            except Exception:
                pass  # a missed beat only matters if every beat misses

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)
        return False


def fix_next(db_path, repo_dir=".", tirion_cmd=None, log=None,
             lease_seconds=DEFAULT_LEASE_SECONDS,
             heartbeat_seconds=DEFAULT_HEARTBEAT_SECONDS):
    """Claim one ticket and attempt a fix; returns None when the queue is empty."""
    def emit(event, **fields):
        if log:
            log(event, **fields)

    ticket = ledger.claim_next(
        db_path, lease_seconds=lease_seconds, branch=branch_name
    )
    if ticket is None:
        emit("fixer.idle")
        return None
    ticket_id = ticket["id"]
    branch = ticket.get("branch") or branch_name(ticket_id)
    base = _current_branch(repo_dir)
    if base is None or base == branch:
        # Resumed on the fix branch after a crash; base is main/master.
        base = _default_base(repo_dir)
    emit("fixer.claimed", ticket=ticket_id, branch=branch,
         attempts=ticket.get("attempts"))

    def fail(reason, note, detail=None):
        ledger.mark_failed(db_path, ticket_id, note)
        fields = {"ticket": ticket_id, "reason": reason}
        if detail:
            fields["detail"] = detail
        emit("fixer.failed", **fields)
        if base and base != branch:
            git(repo_dir, "checkout", base)
        return {"ticket": ticket_id, "ok": False, "branch": branch, "reason": reason}

    # Budget circuit breaker: check affordability before spending anything,
    # but pre-deduct only after the branch checkout succeeds (below), so a
    # checkout failure is never charged.
    if not budget.can_afford(db_path):
        ledger.release(db_path, ticket_id, "budget exhausted; not attempted")
        emit("fixer.budget_exhausted", ticket=ticket_id,
             spent_cny=round(budget.spent_cny(db_path), 2),
             cap_cny=budget.cap_cny())
        return {"ticket": ticket_id, "ok": False, "branch": branch,
                "reason": "budget_exhausted"}

    with _Heartbeat(db_path, ticket_id, lease_seconds, heartbeat_seconds):
        checkout, reused = _checkout_fix_branch(repo_dir, branch)
        if checkout.returncode != 0:
            result = fail("branch_failed", "branch failed",
                          checkout.stderr.strip())
            result["branch"] = None
            return result
        if reused:
            emit("fixer.branch_reused", ticket=ticket_id, branch=branch)

        reserve = budget.ticket_reserve_cny()
        ledger.add_cost(db_path, ticket_id, reserve)
        emit("fixer.budget_reserved", ticket=ticket_id, reserve_cny=reserve,
             spent_cny=round(budget.spent_cny(db_path), 2),
             cap_cny=budget.cap_cny())

        try:
            agent = invoke_agent(ticket, repo_dir, tirion_cmd)
        except Exception as exc:
            return fail("agent_error", "agent error", str(exc))
        emit("fixer.agent_done", ticket=ticket_id, returncode=agent.returncode)
        if agent.returncode != 0:
            return fail("agent_failed", "agent failed",
                        (agent.stdout + agent.stderr)[-2000:])

        test_code, output = run_tests(repo_dir)
        if test_code != 0:
            return fail("tests_failed", "tests failed", output[-2000:])
        emit("fixer.tests_passed", ticket=ticket_id)

        if not git(repo_dir, "status", "--porcelain").stdout.strip():
            if _commits_ahead(repo_dir, base, branch) > 0:
                # A crashed earlier attempt already committed the fix.
                # Not done yet: the ticket stays claimed until the gate
                # merge lands (cli._run_one marks it done / escalated).
                emit("fixer.committed", ticket=ticket_id, branch=branch,
                     reused_commit=True)
                return {"ticket": ticket_id, "ok": True, "branch": branch}
            return fail("no_changes", "no changes produced")

        git(repo_dir, "add", "-A")
        commit = git(repo_dir, "commit", "-m",
                     f"fix: {ticket['title']} ({ticket_id})")
        if commit.returncode != 0:
            return fail("commit_failed", "commit failed",
                        (commit.stdout + commit.stderr)[-2000:])

    # Committed, but deliberately not mark_done: done is recorded by
    # cli._run_one only after the gate merge succeeds.
    emit("fixer.committed", ticket=ticket_id, branch=branch)
    return {"ticket": ticket_id, "ok": True, "branch": branch}
