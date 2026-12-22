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

import contextlib
import importlib.util
import logging
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import textwrap
import threading
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from . import budget, config, ledger


logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 180.0  # short lease: VM kills ~15min
DEFAULT_HEARTBEAT_SECONDS = 30.0
DEFAULT_AGENT_TIMEOUT_SECONDS = 900.0
DEFAULT_TEST_TIMEOUT_SECONDS = 600.0
DEFAULT_AGENT_LOG_MAX_BYTES = 1024 * 1024
_TEST_EXCLUDED_DIRS = frozenset({
    "node_modules", "vendor", ".venv", "venv", "__pycache__", "dist", "build",
    "omega-agent",
})
_AGENT_LOG_TRUNCATION_MARKER = b"\n... [truncated] ...\n"

FIX_PROMPT_TEMPLATE = (
    "Fix the following SonarQube issue in this repository. Make the smallest "
    "safe change, keep the tests passing, and do not run git commit "
    "(Night Medic commits for you).\n\n"
    "Ticket: {id}\n"
    "Title: {title}\n"
    "Location: {location}\n"
    "Rule: {rule}\n"
    "Message: {message}\n\n"
    "Constraints:\n"
    "- Keep the change minimal and safe; do not refactor unrelated code.\n"
    "- Do not weaken, delete or skip existing tests; add or adjust tests "
    "to prove the fix.\n"
    "- Do not touch logs/, *.db files or reports/.\n"
    "- Do not modify .github/ CI configuration or Sonar config "
    "(sonar-project.properties).\n"
    "- Do not run git commit; Night Medic commits for you.\n\n"
    "Acceptance criteria:\n"
    "- The reported issue is fixed with the smallest safe change.\n"
    "- Unit tests prove the change and no existing test is weakened.\n"
    "- The full test suite passes: "
    "python3 -m unittest discover -s tests -p 'test_*.py'\n"
)


def run(cmd: Sequence[str], cwd: str | Path,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    """Run a command in cwd capturing text output.
    Arguments: cmd is the argv sequence, cwd the working directory, and
    timeout optional seconds before TimeoutExpired. Returns a
    CompletedProcess; OSError for a missing executable and
    subprocess.TimeoutExpired on timeout propagate unchanged.
    """
    return subprocess.run(  # noqa: S603 - argv list, no shell; callers pass fixed commands
        cmd, cwd=str(cwd), text=True, capture_output=True, timeout=timeout
    )


def git(repo_dir: str | Path, *args: str) -> subprocess.CompletedProcess:
    """Run git with args in repo_dir.
    Arguments: repo_dir is the repository directory and *args are the git
    subcommand and flags. Returns the CompletedProcess; non-zero exit statuses
    are returned rather than raised, while OSError when git cannot be executed
    propagates.
    """
    return run(["git", *args], repo_dir)


def test_timeout_seconds() -> float:
    """Test timeout from ``NM_TEST_TIMEOUT_SECONDS`` (fail-closed)."""
    name = "NM_TEST_TIMEOUT_SECONDS"
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return DEFAULT_TEST_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as err:
        raise ValueError(
            f"{name}={raw!r} is not a number; refusing to guess a test timeout"
        ) from err
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"{name}={raw!r} must be a positive number of seconds; "
            "refusing to guess a test timeout"
        )
    return value


def run_tests(repo_dir: str | Path = ".",
              timeout: float | None = None) -> tuple[int, str]:
    """Run pytest when importable, otherwise unittest discovery per test root."""
    repo = Path(repo_dir)
    _skip = os.environ.pop("NM_SKIP_GATE_TESTS", None)
    try:
        if timeout is None:
            timeout = test_timeout_seconds()
        return _run_tests_inner(repo, timeout)
    finally:
        if _skip is not None:
            os.environ["NM_SKIP_GATE_TESTS"] = _skip


def _run_tests_inner(repo: Path, timeout: float) -> tuple[int, str]:
    if importlib.util.find_spec("pytest") is not None:
        proc = run([sys.executable, "-m", "pytest", "-q"], repo, timeout=timeout)
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    roots = sorted({
        path.parent.relative_to(repo)
        for path in repo.rglob("test_*.py")
        if not any(
            part.startswith(".") or part in _TEST_EXCLUDED_DIRS
            for part in path.relative_to(repo).parts
        )
    })
    if not roots:
        return 0, "no tests found"
    outputs = []
    for root in roots:
        proc = run(
            [
                sys.executable, "-m", "unittest", "discover",
                "-s", str(root), "-p", "test_*.py",
            ],
            repo,
            timeout=timeout,
        )
        outputs.append(f"[{root}] rc={proc.returncode}\n{proc.stdout}{proc.stderr}")
        if proc.returncode != 0:
            return proc.returncode, "\n".join(outputs).strip()
    return 0, "\n".join(outputs).strip()


def branch_name(ticket_id: object) -> str:
    """Build a safe fix branch name from ticket_id.
    Arguments: ticket_id is any object stringified into the branch slug.
    Returns ``fix/<slug>`` with unsafe characters collapsed to hyphens,
    falling back to ``fix/ticket`` when the slug is empty.
    """
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(ticket_id)).strip("-.")
    return f"fix/{slug or 'ticket'}"


def _recent_commit_subjects(repo_dir: str | Path,
                            base: str | None = None,
                            limit: int = 5) -> list[str]:
    """Best-effort last ``limit`` commit subjects from the base branch."""
    try:
        ref = base or _default_base(repo_dir) or _current_branch(repo_dir)
        if not ref:
            return []
        proc = git(repo_dir, "log", "-n", str(limit), "--format=%s", ref)
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()][:limit]


def build_prompt(ticket: Mapping[str, Any], repo_dir: str | Path = ".",
                 base: str | None = None,
                 recent_commits: Sequence[str] | None = None) -> str:
    """Build the agent prompt for a ticket.
    Arguments: ticket supplies id, title, file, line, rule and message;
    repo_dir and base locate the base branch for recent commit subjects, and
    recent_commits optionally overrides that lookup. Returns the rendered
    FIX_PROMPT_TEMPLATE plus a recent-commits section; a ticket missing id or
    title raises KeyError.
    """
    if ticket.get("file"):
        location = f"{ticket.get('file', '')}:{ticket.get('line', 0)}"
    else:
        location = "unknown file"
    prompt = FIX_PROMPT_TEMPLATE.format(
        id=ticket['id'],
        title=ticket['title'],
        location=location,
        rule=ticket.get('rule') or 'n/a',
        message=ticket.get('message') or ticket['title'],
    )
    if recent_commits is None:
        recent_commits = _recent_commit_subjects(repo_dir, base=base)
    if recent_commits:
        prompt += (
            "\nRecent commits on the base branch:\n"
            + "\n".join(f"- {subject}" for subject in recent_commits)
            + "\n"
        )
    return prompt


def _commit_message(ticket: Mapping[str, Any]) -> tuple[str, str]:
    """Subject plus an audit body naming ticket, rule, location and issue."""
    title = str(ticket.get("title") or "").strip() or str(ticket["id"])
    subject = f"fix: {title} ({ticket['id']})"
    location = (
        f"{ticket.get('file')}:{ticket.get('line', 0)}"
        if ticket.get("file") else "unknown file"
    )
    message = " ".join(str(ticket.get("message") or title).split())
    if len(message) > 500:
        message = message[:497].rstrip() + "..."
    body = "\n".join((
        f"Ticket: {ticket['id']}",
        f"Rule: {ticket.get('rule') or 'n/a'}",
        f"Location: {location}",
        textwrap.fill(message, width=72, initial_indent="Message: ",
                      subsequent_indent="  "),
    ))
    return subject, body


def agent_timeout_seconds() -> float:
    """Agent timeout from ``NM_AGENT_TIMEOUT_SECONDS`` or config (fail-closed)."""
    name = "NM_AGENT_TIMEOUT_SECONDS"
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        configured = config.positive_float(
            "agent", "timeout_seconds", "an agent timeout"
        )
        return DEFAULT_AGENT_TIMEOUT_SECONDS if configured is None else configured
    try:
        value = float(raw)
    except ValueError as err:
        raise ValueError(
            f"{name}={raw!r} is not a number; refusing to guess an agent timeout"
        ) from err
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"{name}={raw!r} must be a positive number of seconds; "
            "refusing to guess an agent timeout"
        )
    return value


def invoke_agent(ticket: Mapping[str, Any], repo_dir: str | Path = ".",
                 tirion_cmd: str | None = None,
                 timeout: float | None = None,
                 base: str | None = None) -> subprocess.CompletedProcess:
    """Run the Tirion CLI once against a ticket in its own process group.
    Arguments: ticket and repo_dir feed build_prompt, tirion_cmd overrides
    TIRION_CMD (default ``tirion``), timeout overrides agent_timeout_seconds,
    and base selects the prompt's base branch. Returns a CompletedProcess with
    captured stdout/stderr; on timeout it kills the whole process group and
    raises subprocess.TimeoutExpired with any partial output.
    """
    raw = tirion_cmd or os.environ.get("TIRION_CMD", "tirion")
    cmd = shlex.split(raw) + [
        "--prompt", build_prompt(ticket, repo_dir=repo_dir, base=base)
    ]
    if timeout is None:
        timeout = agent_timeout_seconds()
    # Run in its own session/process group so a timeout can kill the agent
    # and every child it spawned, not just the direct child.
    proc = subprocess.Popen(  # noqa: S603 - argv list, no shell; operator configures agent command
        cmd, cwd=str(repo_dir), text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as err:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
        raise subprocess.TimeoutExpired(
            cmd, timeout, output=stdout, stderr=stderr
        ) from err
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def parse_agent_cost(stdout: str | None) -> float | None:
    """Extract agent cost (CNY) from combined stdout+stderr text.

    Tirion reports its fee on stderr (``... tokens, $0.01``), so callers
    must pass stdout and stderr together; parsing stdout alone recorded
    ¥0.00 for every real ticket (2026-12-21).  Priority: explicit
    ``NM_COST_CNY=`` marker, then Tirion's ``tokens, $X`` summary, then
    any bare ``$X`` amount as a last resort.
    """
    if not stdout:
        return None
    cost = None
    for line in stdout.splitlines():
        marker = line.strip()
        if not marker.startswith("NM_COST_CNY="):
            continue
        try:
            value = float(marker.split("=", 1)[1].strip())
        except ValueError:
            continue
        if math.isfinite(value) and value >= 0:
            cost = value
    if cost is None:
        hits = re.findall(r"tokens,\s*\$([0-9]+\.[0-9]+)", stdout)
        if not hits:
            hits = re.findall(r"\$([0-9]+\.[0-9]+)", stdout)
        if hits:
            cost = float(hits[-1]) * 7.2
    return cost


def _agent_log_path(ticket_id: object) -> Path:
    """Path for a ticket's agent log: logs/ or NM_LOG_PATH's directory."""
    override = os.environ.get("NM_LOG_PATH")
    log_dir = Path(override).parent if override else Path("logs")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(ticket_id)).strip("-.")
    return log_dir / f"agent-{slug or 'ticket'}.log"


def _truncate_middle(data: bytes, max_bytes: int) -> bytes:
    """Keep the head and tail, dropping bytes from the middle to fit the cap."""
    if len(data) <= max_bytes:
        return data
    marker = _AGENT_LOG_TRUNCATION_MARKER
    if max_bytes <= len(marker):
        return data[:max_bytes]
    keep = max_bytes - len(marker)
    head = keep // 2
    tail = keep - head
    return data[:head] + marker + data[-tail:]


def _persist_agent_log(ticket_id: str, stdout: str | None,
                       stderr: str | None,
                       emit: Callable[..., Any]) -> Path | None:
    """Persist full agent stdout/stderr to logs/agent-<ticket>.log (capped)."""
    path = _agent_log_path(ticket_id)
    content = (
        "--- stdout ---\n" + (stdout or "") + "\n"
        "--- stderr ---\n" + (stderr or "") + "\n"
    ).encode("utf-8", errors="replace")
    data = _truncate_middle(content, DEFAULT_AGENT_LOG_MAX_BYTES)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError as exc:
        emit("fixer.agent_log_failed", ticket=ticket_id, path=str(path),
             detail=str(exc))
        return None
    emit("fixer.agent_log", ticket=ticket_id, path=str(path))
    return path


def _record_actual_cost(db_path: str | Path, ticket_id: str,
                        stdout: str | None,
                        emit: Callable[..., Any],
                        stderr: str | None = None) -> float | None:
    # Tirion prints its fee summary to stderr; stdout alone misses it.
    actual = parse_agent_cost((stdout or "") + "\n" + (stderr or ""))
    if actual is None:
        emit("fixer.actual_cost_unknown", ticket=ticket_id)
        return None
    stored = ledger.add_actual_cost(db_path, ticket_id, actual)
    emit("fixer.actual_cost", ticket=ticket_id, actual_cost_cny=actual,
         total_actual_cost_cny=stored)
    return actual


def _current_branch(repo_dir: str | Path) -> str | None:
    proc = git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD")
    name = proc.stdout.strip()
    return name if proc.returncode == 0 and name and name != "HEAD" else None


def _default_base(repo_dir: str | Path) -> str | None:
    for candidate in ("main", "master"):
        if _branch_exists(repo_dir, candidate):
            return candidate
    return None


def _branch_exists(repo_dir: str | Path, branch: str) -> bool:
    proc = git(repo_dir, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
    return proc.returncode == 0


def _stash_failed_work(repo_dir: str | Path, ticket_id: str,
                       emit: Callable[..., Any]) -> str | None:
    """Stash uncommitted agent edits under a named stash, never discard."""
    status = git(repo_dir, "status", "--porcelain")
    if status.returncode != 0 or not status.stdout.strip():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    message = f"night-medic-failed-{ticket_id}-{stamp}"
    stash = git(repo_dir, "stash", "push", "-u", "-m", message)
    if stash.returncode == 0:
        emit("fixer.stashed", ticket=ticket_id, stash=message)
        return message
    emit("fixer.stash_failed", ticket=ticket_id, stash=message,
         detail=(stash.stdout + stash.stderr).strip()[-2000:])
    return None


def _checkout_fix_branch(repo_dir: str | Path, branch: str,
                         base: str | None = None
                         ) -> tuple[subprocess.CompletedProcess, bool]:
    """Check out the fix branch, reusing it if a prior attempt created it."""
    if _branch_exists(repo_dir, branch):
        return git(repo_dir, "checkout", branch), True
    if base:
        return git(repo_dir, "checkout", "-b", branch, base), False
    return git(repo_dir, "checkout", "-b", branch), False


def _changed_files(repo_dir: str | Path) -> list[str]:
    proc = git(repo_dir, "status", "--porcelain", "--untracked-files=all")
    if proc.returncode != 0:
        return []
    files = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if len(path) >= 2 and path[0] == path[-1] == '"':
            path = path[1:-1]
        if path:
            files.append(path)
    return files


def _is_test_path(path: str) -> bool:
    path = path.replace("\\", "/")
    if path.startswith("tests/"):
        return True
    parts = path.split("/")
    return (len(parts) == 2 and parts[0] == "sample_target"
            and parts[1].startswith("test_") and parts[1].endswith(".py"))


def _tests_only_allowed(ticket: Mapping[str, Any]) -> bool:
    """True when the ticket itself asks for test/coverage work.

    The tests-only guard exists to stop an agent gaming a source fix by
    only adding a test.  It must not kill tickets whose whole point is
    tests: coverage gaps, test-file docstrings/ruff findings, or explicit
    add-tests work (15 such tickets were mis-killed on 2026-12-21).
    """
    if _is_test_path(str(ticket.get("file") or "")):
        return True
    rule = str(ticket.get("rule") or "").lower()
    if rule.startswith(("coverage/", "findings/coverage")):
        return True
    title = str(ticket.get("title") or "").strip().lower()
    return title.startswith((
        "cover uncovered", "add tests", "add unit tests",
        "add focused tests", "document public functions in tests/",
        "document public functions in sample_target/test_",
    ))


def _commits_ahead(repo_dir: str | Path, base: str | None,
                   branch: str | None) -> int:
    if not base or base == branch:
        return 0
    proc = git(repo_dir, "rev-list", "--count", f"{base}..{branch}")
    try:
        return int(proc.stdout.strip()) if proc.returncode == 0 else 0
    except ValueError:
        return 0


class _Heartbeat:
    """Renew a ticket's lease in the background while the agent runs."""

    def __init__(self, db_path: str | Path, ticket_id: str,
                 lease_seconds: float, interval: float,
                 on_error: Callable[[Exception, int], None] | None = None
                 ) -> None:
        self._db_path = db_path
        self._ticket_id = ticket_id
        self._lease_seconds = lease_seconds
        self._interval = interval
        self._on_error = on_error
        self._failures = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._loop, name=f"nm-heartbeat-{ticket_id}", daemon=True
        )

    @property
    def consecutive_failures(self) -> int:
        """Return the count of consecutive lease-renewal failures.
        Takes no arguments beyond the heartbeat instance and returns an int;
        the count is incremented on each renewal exception and reset to zero
        after a successful renewal.
        """
        return self._failures

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                ledger.renew_lease(self._db_path, self._ticket_id, self._lease_seconds)
            except Exception as exc:
                self._failures += 1
                if self._on_error is not None:
                    try:
                        self._on_error(exc, self._failures)
                    except Exception:
                        # never let reporting kill the renew loop
                        logger.debug("heartbeat on_error callback failed", exc_info=True)
            else:
                self._failures = 0

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> bool:
        self._stop.set()
        self._thread.join(timeout=5)
        return False


def _pre_claim_dirty_guard(
    repo_dir: str | Path,
    emit: Callable[..., None],
) -> dict[str, Any] | None:
    """Refuse or recover a dirty worktree before claiming a ticket."""
    status = git(repo_dir, "status", "--porcelain")
    if not status.stdout.strip():
        return None
    cur = _current_branch(repo_dir)
    if cur and cur.startswith("fix/"):
        # Crash leftover from a killed agent on its own fix branch:
        # stash (never discard) and proceed instead of stalling the
        # whole shift until an operator cleans up.
        emit("fixer.dirty_resume_stash", branch=cur,
             detail=status.stdout.strip()[-2000:])
        _stash_failed_work(repo_dir, cur.split("/", 1)[1], emit)
        git(repo_dir, "checkout", _default_base(repo_dir) or "main")
        return None
    emit("fixer.dirty_tree", detail=status.stdout.strip()[-2000:])
    return {"ticket": None, "ok": False, "branch": None,
            "reason": "dirty_tree"}


def _resolve_base(repo_dir: str | Path, branch: str) -> str | None:
    """Resolve the base branch without inheriting a foreign fix branch."""
    base = _default_base(repo_dir) or _current_branch(repo_dir)
    if base == branch:
        base = _default_base(repo_dir)
    return base


def _ticket_branch(ticket: Mapping[str, Any], ticket_id: str) -> str:
    """Return the ticket's existing fix branch or derive a fresh one."""
    return str(ticket.get("branch") or branch_name(ticket_id))


def _emit_event(
    log: Callable[..., Any] | None,
    event: str,
    fields: dict[str, Any],
) -> None:
    """Forward one structured event to the optional log callback."""
    if log:
        log(event, **fields)


def _fail_ticket(
    db_path: str | Path,
    repo_dir: str | Path,
    ticket_id: str,
    branch: str,
    base: str | None,
    emit: Callable[..., None],
    agent_ran: bool,
    reason: str,
    note: str,
    detail: str | None,
) -> dict[str, Any]:
    """Record a failed fix attempt and restore the base branch."""
    if agent_ran:
        _stash_failed_work(repo_dir, ticket_id, emit)
    ledger.mark_failed(db_path, ticket_id, note)
    fields: dict[str, Any] = {"ticket": ticket_id, "reason": reason}
    if detail:
        fields["detail"] = detail
    emit("fixer.failed", **fields)
    if base and base != branch:
        git(repo_dir, "checkout", base)
    return {"ticket": ticket_id, "ok": False, "branch": branch,
            "reason": reason}


def _budget_guard(
    db_path: str | Path,
    ticket: Mapping[str, Any],
    ticket_id: str,
    branch: str,
    emit: Callable[..., None],
) -> dict[str, Any] | None:
    """Release the ticket untouched when the budget is exhausted."""
    if budget.can_afford(db_path, severity=ticket.get("severity")):
        return None
    ledger.release(db_path, ticket_id, "budget exhausted; not attempted")
    emit("fixer.budget_exhausted", ticket=ticket_id,
         spent_cny=round(budget.spent_cny(db_path), 2),
         cap_cny=budget.cap_cny())
    return {"ticket": ticket_id, "ok": False, "branch": branch,
            "reason": "budget_exhausted"}


def _sync_reused_branch(
    repo_dir: str | Path,
    ticket_id: str,
    branch: str,
    base: str | None,
    fail: Callable[..., dict[str, Any]],
    emit: Callable[..., None],
) -> dict[str, Any] | None:
    """Merge base into a reused fix branch when it is behind."""
    emit("fixer.branch_reused", ticket=ticket_id, branch=branch)
    # A branch created by an earlier attempt may predate ops fixes
    # merged to base since (2026-12-20: stale branches lost the
    # proxy-env fix and every agent call failed DNS). Sync base in.
    if base and base != branch:
        anc = git(repo_dir, "merge-base", "--is-ancestor", base, branch)
        if anc.returncode != 0:
            m = git(repo_dir, "merge", "--no-edit", base)
            if m.returncode != 0:
                git(repo_dir, "merge", "--abort")
                return fail("branch_stale_conflict",
                            "fix branch conflicts with base",
                            (m.stdout + m.stderr).strip()[-2000:])
            emit("fixer.branch_synced", ticket=ticket_id, base=base)
    return None


def _prepare_fix_branch(
    repo_dir: str | Path,
    ticket_id: str,
    branch: str,
    base: str | None,
    fail: Callable[..., dict[str, Any]],
    emit: Callable[..., None],
) -> dict[str, Any] | None:
    """Check out the fix branch, sync a reused branch, and verify clean state."""
    checkout, reused = _checkout_fix_branch(repo_dir, branch, base)
    if checkout.returncode != 0:
        result = fail("branch_failed", "branch failed", checkout.stderr.strip())
        result["branch"] = None
        return result
    if reused:
        failure = _sync_reused_branch(repo_dir, ticket_id, branch, base, fail, emit)
        if failure is not None:
            return failure
    status = git(repo_dir, "status", "--porcelain")
    if status.stdout.strip():
        return fail("dirty_tree", "dirty tree",
                    status.stdout.strip()[-2000:])
    return None


def _reserve_budget(
    db_path: str | Path,
    ticket: Mapping[str, Any],
    ticket_id: str,
    emit: Callable[..., None],
) -> None:
    """Reserve the ticket's estimated cost after branch checkout succeeds."""
    reserve = budget.reserve_for_severity(ticket.get("severity"))
    ledger.add_cost(db_path, ticket_id, reserve)
    emit("fixer.budget_reserved", ticket=ticket_id, reserve_cny=reserve,
         spent_cny=round(budget.spent_cny(db_path), 2),
         cap_cny=budget.cap_cny())


def _run_agent_phase(
    db_path: str | Path,
    ticket: Mapping[str, Any],
    repo_dir: str | Path,
    tirion_cmd: str | None,
    timeout: float,
    base: str | None,
    ticket_id: str,
    branch: str,
    fail: Callable[..., dict[str, Any]],
    emit: Callable[..., None],
) -> dict[str, Any] | None:
    """Invoke the agent, record cost/logs, and validate its result."""
    try:
        agent = invoke_agent(ticket, repo_dir, tirion_cmd, timeout=timeout,
                             base=base)
    except Exception as exc:
        output = getattr(exc, "output", None)
        if isinstance(output, str):
            stderr = getattr(exc, "stderr", None)
            _record_actual_cost(
                db_path, ticket_id, output, emit,
                stderr=stderr if isinstance(stderr, str) else None)
            _persist_agent_log(
                ticket_id, output,
                stderr if isinstance(stderr, str) else "", emit,
            )
        return fail("agent_error", "agent error", str(exc))
    _record_actual_cost(db_path, ticket_id, agent.stdout, emit,
                        stderr=agent.stderr)
    _persist_agent_log(ticket_id, agent.stdout, agent.stderr, emit)
    emit("fixer.agent_done", ticket=ticket_id, returncode=agent.returncode)
    current_branch = _current_branch(repo_dir)
    if current_branch != branch:
        found = current_branch or "detached HEAD"
        return fail("branch_switched", f"agent switched branch to {found}",
                    f"expected {branch}, found {found}")
    if agent.returncode != 0:
        return fail("agent_failed", "agent failed",
                    (agent.stdout + agent.stderr)[-2000:])
    return None


def _check_test_changes(
    repo_dir: str | Path,
    ticket: Mapping[str, Any],
    ticket_id: str,
    fail: Callable[..., dict[str, Any]],
    emit: Callable[..., None],
) -> dict[str, Any] | None:
    """Reject test-only changes unless the ticket explicitly allows them."""
    changed = _changed_files(repo_dir)
    touched_tests = [p for p in changed if _is_test_path(p)]
    if changed and len(touched_tests) == len(changed):
        if _tests_only_allowed(ticket):
            emit("fixer.tests_only_allowed", ticket=ticket_id,
                 files=touched_tests)
        else:
            return fail("tests_only_change", "tests only change",
                        "\n".join(changed)[-2000:])
    if touched_tests:
        emit("fixer.tests_touched", ticket=ticket_id, files=touched_tests)
    return None


def _run_tests_phase(
    repo_dir: str | Path,
    ticket_id: str,
    fail: Callable[..., dict[str, Any]],
    emit: Callable[..., None],
) -> dict[str, Any] | None:
    """Run the target suite and fail the attempt on a non-zero status."""
    test_code, output = run_tests(repo_dir)
    if test_code != 0:
        return fail("tests_failed", "tests failed", output[-2000:])
    emit("fixer.tests_passed", ticket=ticket_id)
    return None


def _commit_phase(
    repo_dir: str | Path,
    ticket: Mapping[str, Any],
    ticket_id: str,
    branch: str,
    base: str | None,
    fail: Callable[..., dict[str, Any]],
    emit: Callable[..., None],
) -> dict[str, Any] | None:
    """Commit the agent's changes or return a terminal failure result."""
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
    subject, body = _commit_message(ticket)
    commit = git(repo_dir, "commit", "-m", subject, "-m", body)
    if commit.returncode != 0:
        return fail("commit_failed", "commit failed",
                    (commit.stdout + commit.stderr)[-2000:])
    return None


def fix_next(db_path: str | Path, repo_dir: str | Path = ".",
             tirion_cmd: str | None = None,
             log: Callable[..., Any] | None = None,
             lease_seconds: float = DEFAULT_LEASE_SECONDS,
             heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
             max_attempts: int = 3) -> dict[str, Any] | None:
    """Claim one ticket and attempt a fix; returns None when the queue is empty."""
    def emit(event: str, **fields: Any) -> None:
        """Report one fixer event to the optional log callback.
        Arguments: event is the event name and **fields are structured
        attributes forwarded verbatim. Returns None; when log is None the
        event is dropped silently, and exceptions from log propagate to the
        caller.
        """
        _emit_event(log, event, fields)

    timeout = agent_timeout_seconds()
    # Dirty-tree guard BEFORE claiming: a crash/restart can leave the
    # previous ticket's uncommitted edits in the tree. Claiming first and
    # failing on dirty_tree burns one fresh ticket per dispatch round
    # (2026-12-20: NM-142..159 burned in ~2 minutes). Refuse without
    # touching the queue; the dispatcher waits for an operator to clean up.
    refusal = _pre_claim_dirty_guard(repo_dir, emit)
    if refusal is not None:
        return refusal
    ticket = ledger.claim_next(
        db_path, lease_seconds=lease_seconds, branch=branch_name,
        max_attempts=max_attempts,
    )
    if ticket is None:
        emit("fixer.idle")
        return None
    ticket_id = ticket["id"]
    branch = _ticket_branch(ticket, ticket_id)
    base = _resolve_base(repo_dir, branch)
    emit("fixer.claimed", ticket=ticket_id, branch=branch,
         attempts=ticket.get("attempts"))

    agent_ran = False

    def fail(reason: str, note: str,
             detail: str | None = None) -> dict[str, Any]:
        """Record a failed fix attempt for the claimed ticket.
        Arguments: reason is the machine-readable failure key, note is the
        ledger note, and detail is optional extra context for the log event.
        Returns the failure result dict; stashes uncommitted edits when the
        agent ran, marks the ticket failed, emits fixer.failed, and checks out
        base when possible.
        """
        return _fail_ticket(db_path, repo_dir, ticket_id, branch, base, emit,
                            agent_ran, reason, note, detail)

    # Budget circuit breaker: check affordability before spending anything,
    # but pre-deduct only after the branch checkout succeeds (below), so a
    # checkout failure is never charged.
    exhausted = _budget_guard(db_path, ticket, ticket_id, branch, emit)
    if exhausted is not None:
        return exhausted

    def heartbeat_failed(exc: Exception, consecutive: int) -> None:
        """Emit a fixer.heartbeat_failed log event for a lease-renewal error.
        Arguments: exc is the exception raised by the renewal attempt and
        consecutive is the running failure count. Returns None; when no log
        callback was supplied the event is dropped, and exceptions from emit
        are swallowed by the heartbeat loop's error-reporting guard.
        """
        emit("fixer.heartbeat_failed", ticket=ticket_id,
             consecutive=consecutive, detail=str(exc))

    with _Heartbeat(db_path, ticket_id, lease_seconds, heartbeat_seconds,
                    on_error=heartbeat_failed):
        prepared = _prepare_fix_branch(
            repo_dir, ticket_id, branch, base, fail, emit)
        if prepared is not None:
            return prepared

        _reserve_budget(db_path, ticket, ticket_id, emit)

        agent_ran = True
        agent_failure = _run_agent_phase(
            db_path, ticket, repo_dir, tirion_cmd, timeout, base,
            ticket_id, branch, fail, emit)
        if agent_failure is not None:
            return agent_failure

        change_failure = _check_test_changes(repo_dir, ticket, ticket_id,
                                             fail, emit)
        if change_failure is not None:
            return change_failure

        tests_failure = _run_tests_phase(repo_dir, ticket_id, fail, emit)
        if tests_failure is not None:
            return tests_failure

        commit_result = _commit_phase(repo_dir, ticket, ticket_id, branch,
                                      base, fail, emit)
        if commit_result is not None:
            return commit_result

    # Committed, but deliberately not mark_done: done is recorded by
    # cli._run_one only after the gate merge succeeds.
    emit("fixer.committed", ticket=ticket_id, branch=branch)
    return {"ticket": ticket_id, "ok": True, "branch": branch}
