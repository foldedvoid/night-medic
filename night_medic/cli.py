"""Command-line interface for Night Medic."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import (
    __version__, budget, chronicler, config, fixer, gatekeeper, ledger, scout
)

LOG_PATH = Path("logs/run.jsonl")
STOP_FILE = Path("logs/STOP")
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_CHECKPOINT_MINUTES = 60
SONAR_PROBE_TIMEOUT = 5.0
STATUSES = ("open", "claimed", "done", "failed", "escalated")


def _log_path() -> Path:
    override = os.environ.get("NM_LOG_PATH")
    return Path(override) if override else LOG_PATH


def _stop_file_path() -> Path:
    override = os.environ.get("NM_STOP_FILE")
    return Path(override) if override else STOP_FILE


def _stop_requested() -> bool:
    """True when the operator dropped a stop file for a graceful loop exit."""
    return _stop_file_path().exists()


def _log_max_bytes() -> int:
    raw = os.environ.get("NM_LOG_MAX_BYTES")
    if raw is None or raw.strip() == "":
        return DEFAULT_LOG_MAX_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"NM_LOG_MAX_BYTES={raw!r} is not an integer; refusing to guess a log cap"
        ) from exc
    if value <= 0:
        raise ValueError(
            f"NM_LOG_MAX_BYTES={raw!r} must be positive; refusing to guess a log cap"
        )
    return value


def _checkpoint_seconds() -> int:
    """Interval between run-loop checkpoint reports (0 disables)."""
    raw = os.environ.get("NM_CHECKPOINT_MINUTES")
    if raw is None or raw.strip() == "":
        minutes = config.non_negative_int(
            "loop", "checkpoint_minutes", "a checkpoint interval"
        )
        if minutes is None:
            return DEFAULT_CHECKPOINT_MINUTES * 60
        return minutes * 60
    try:
        minutes = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"NM_CHECKPOINT_MINUTES={raw!r} is not an integer; "
            "refusing to guess a checkpoint interval"
        ) from exc
    if minutes < 0:
        raise ValueError(
            f"NM_CHECKPOINT_MINUTES={raw!r} must be >= 0 "
            "(0 disables checkpoints); refusing to guess a checkpoint interval"
        )
    return minutes * 60


def _checkpoint_due(last_checkpoint: float, now: float,
                    interval_seconds: float) -> bool:
    """True when a periodic checkpoint is due; a non-positive interval disables."""
    if interval_seconds <= 0:
        return False
    return now - last_checkpoint >= interval_seconds


def log_event(event: str, **fields: Any) -> dict[str, Any]:
    """Append one structured event to the JSONL log and return its entry.
    Arguments: event is the event name and **fields are extra JSON-serializable
    attributes merged into the record. Returns the written dict. Raises OSError
    if the log directory or file cannot be created or written, and ValueError
    if NM_LOG_MAX_BYTES is not a positive integer; the log is rotated to
    ``<name>.1`` once it exceeds the cap before appending.
    """
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": event,
        **fields,
    }
    path = _log_path()
    max_bytes = _log_max_bytes()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > max_bytes:
        os.replace(path, path.with_name(path.name + ".1"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return entry


def _scout_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    """Build scout.fetch_issues keyword arguments from CLI options; returns dict."""
    kwargs: dict[str, Any] = {
        "project_key": args.project or None,
        "fixture_path": args.fixture,
        "force_sonar": args.sonar,
    }
    for attr, key in (
        ("min_severity", "min_severity"),
        ("types", "types"),
        ("ruff_file", "ruff_path"),
        ("jsonl_file", "jsonl_path"),
        ("branch", "branch"),
    ):
        value = getattr(args, attr, None)
        if value:
            kwargs[key] = value
    return kwargs


def _scout_source(args: argparse.Namespace) -> str:
    """Return the scout source label implied by CLI options; returns str."""
    if args.sonar or args.project:
        return "sonar"
    if getattr(args, "ruff_file", None):
        return "ruff"
    if getattr(args, "jsonl_file", None):
        return "jsonl"
    return "fixture"


def cmd_scout(args: argparse.Namespace) -> int:
    """Fetch issues and upsert them into the ledger; return the exit code.
    Arguments: args carries the ``scout`` subcommand options (project, fixture,
    sonar, min_severity, types, ruff_file, jsonl_file, branch, db). Returns 0
    after logging a scout.done event, or 2 when issue fetching raises ValueError
    (the message is printed to stderr and the ledger is left unchanged).
    """
    try:
        issues = scout.fetch_issues(**_scout_kwargs(args))
    except ValueError as exc:
        print(f"scout: {exc}", file=sys.stderr)
        return 2
    added = 0
    for issue in issues:
        fields = {
            "file": issue["file"], "line": issue["line"],
            "message": issue["message"], "rule": issue.get("rule", ""),
            "severity": issue.get("severity", ""),
            "blocked_by": issue.get("blocked_by", ""),
        }
        if ledger.add_ticket(args.db, issue["id"], issue["title"], **fields):
            added += 1
        else:
            ledger.refresh_open_ticket(args.db, issue["id"], issue["title"],
                                       **fields)
    source = _scout_source(args)
    log_event("scout.done", project=args.project, source=source,
              found=len(issues), added=added)
    print(f"scouted {len(issues)} issue(s) from {source}, added {added} new ticket(s)")
    return 0


def cmd_add_ticket(args: argparse.Namespace) -> int:
    """Manually insert an open ticket; returns 0, or 2 on duplicate id.

    Arguments: args carries ``db``, ``ticket_id``, ``title`` and optional
    ``file``, ``line``, ``message``, ``rule``, ``severity`` and ``blocked_by``.
    Returns 0 after inserting a new open ticket, or 2 when the id already exists
    (a clear message is printed to stderr).
    """
    added = ledger.add_ticket(
        args.db, args.ticket_id, args.title, file=args.file,
        line=args.line, message=args.message, rule=args.rule,
        severity=args.severity, blocked_by=args.blocked_by,
    )
    if not added:
        print(f"add-ticket: ticket {args.ticket_id} already exists", file=sys.stderr)
        return 2
    print(f"added ticket {args.ticket_id}")
    return 0


def cmd_prioritize(args: argparse.Namespace) -> int:
    """Set a ticket's manual priority override; returns 0 or 2 when unknown.

    Arguments: args carries ``db`` plus positional ``ticket_id`` and integer
    ``level`` (higher is claimed first). Returns 0 when updated, or 2 when the
    level is negative or the ticket does not exist (message on stderr).
    """
    if args.level < 0:
        print(f"night-medic: priority level must be >= 0 (got {args.level})",
              file=sys.stderr)
        return 2
    if not ledger.set_priority(args.db, args.ticket_id, args.level):
        print(f"prioritize: ticket {args.ticket_id} not found", file=sys.stderr)
        return 2
    print(f"prioritized {args.ticket_id} to {args.level}")
    return 0


def _recover(args: argparse.Namespace) -> tuple[list[dict[str, Any]], str]:
    """Recover lease-expired tickets and park the repo back on the base branch.

    A crashed worker can leave the tree dirty (half-finished agent edits),
    a stale ``.git/index.lock``, and HEAD on a fix branch.  Recovery:
    drop the stale lock, stash any dirty work (never discard it -- the
    stash is named ``night-medic-recovery-<ts>`` for a human to inspect),
    then check out the base branch.  Every step's failure is logged and
    printed, not swallowed.
    """
    recovered = ledger.recover_expired(args.db, max_attempts=args.max_attempts)
    base = args.base or gatekeeper.default_base_branch(args.repo)

    lock_removed = False
    git_dir = fixer.git(args.repo, "rev-parse", "--git-dir")
    if git_dir.returncode == 0:
        lock = Path(args.repo) / git_dir.stdout.strip() / "index.lock"
        if lock.exists():
            try:
                lock.unlink()
                lock_removed = True
            except OSError as exc:
                print(f"recover: could not remove stale {lock}: {exc}",
                      file=sys.stderr)
                log_event("resume.lock_remove_failed", lock=str(lock),
                          detail=str(exc))

    stash_ref = None
    stash_ok = True
    status = fixer.git(args.repo, "status", "--porcelain")
    if status.returncode == 0 and status.stdout.strip():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base_message = f"night-medic-recovery-{stamp}"
        message = base_message
        listed = fixer.git(args.repo, "stash", "list", "--format=%gs")
        existing = {
            line.split(": ", 1)[1]
            for line in listed.stdout.splitlines()
            if ": " in line
        } if listed.returncode == 0 else set()
        suffix = 2
        while message in existing:
            message = f"{base_message}-{suffix}"
            suffix += 1
        stash = fixer.git(args.repo, "stash", "push", "-u", "-m", message)
        stash_ok = stash.returncode == 0
        if stash_ok:
            stash_ref = message
            if message != base_message:
                print(f"recover: stash {base_message!r} already exists; "
                      f"dirty work tree stashed as {message!r} "
                      f"(inspect with: git stash list)")
                log_event("resume.stash_collision", existing=base_message,
                          stash=message)
            else:
                print(f"recover: dirty work tree stashed as {message!r} "
                      f"(inspect with: git stash list)")
        else:
            detail = (stash.stdout + stash.stderr).strip()
            print(f"recover: git stash failed, tree left dirty: {detail}",
                  file=sys.stderr)
            log_event("resume.stash_failed", message=message, detail=detail)

    checkout = fixer.git(args.repo, "checkout", base)
    if checkout.returncode != 0:
        detail = (checkout.stdout + checkout.stderr).strip()
        print(f"recover: checkout of {base} failed: {detail}", file=sys.stderr)
    log_event(
        "resume.recovered",
        recovered=[
            {"ticket": t["id"], "status": t["status"], "attempts": t["attempts"]}
            for t in recovered
        ],
        base=base,
        checkout_ok=checkout.returncode == 0,
        checkout_detail=(checkout.stdout + checkout.stderr).strip()[-500:],
        lock_removed=lock_removed,
        stash=stash_ref,
        stash_ok=stash_ok,
    )
    return recovered, base


def cmd_recover(args: argparse.Namespace) -> int:
    """Recover lease-expired tickets and return the repo to the base branch.
    Arguments: args carries ``db``, ``repo``, ``base`` and ``max_attempts``.
    Returns 0 on success, or 2 when ``max_attempts`` is below 1 (message printed
    to stderr). Git recovery failures are logged and reported by ``_recover``
    without aborting the command.
    """
    if args.max_attempts < 1:
        print(f"night-medic: --max-attempts must be >= 1 "
              f"(got {args.max_attempts})", file=sys.stderr)
        return 2
    recovered, base = _recover(args)
    for ticket in recovered:
        print(f"recovered {ticket['id']}: -> {ticket['status']} "
              f"(attempts={ticket['attempts']})")
    print(f"{len(recovered)} ticket(s) recovered; repo on {base}")
    return 0


def cmd_retry_failed(args: argparse.Namespace) -> int:
    """Reset failed (or escalated) tickets to open and return the exit code.
    Arguments: args carries ``db``, optional ``limit`` and ``include_escalated``.
    Returns 0 after printing and logging the retried tickets, or 2 when ``limit``
    is given below 1 (message printed to stderr, ledger unchanged).
    """
    if args.limit is not None and args.limit < 1:
        print(f"night-medic: --limit must be >= 1 (got {args.limit})",
              file=sys.stderr)
        return 2
    retried = ledger.retry_failed(
        args.db, limit=args.limit, include_escalated=args.include_escalated
    )
    for ticket in retried:
        print(f"retrying {ticket['id']}: -> open (attempts={ticket['attempts']})")
    log_event("retry.done", retried=[t["id"] for t in retried],
              limit=args.limit, include_escalated=args.include_escalated)
    print(f"{len(retried)} ticket(s) reset to open")
    return 0


def _since_epoch(raw: str) -> float:
    """Parse a YYYY-MM-DD date into a UTC epoch timestamp (fail closed)."""
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(
            f"--since={raw!r} is not a YYYY-MM-DD date; refusing to guess a window"
        ) from exc
    return parsed.replace(tzinfo=timezone.utc).timestamp()


def cmd_status(args: argparse.Namespace) -> int:
    """Print ticket counts by status and budget spend; returns 0.
    Arguments: args carries ``db``, optional ``since`` (YYYY-MM-DD, UTC) and
    ``json``. Emits JSON when ``--json`` is set, otherwise aligned text lines.
    Raises ValueError from ``_since_epoch`` for an invalid ``--since`` date or
    from budget helpers when environment settings are invalid.
    """
    since = getattr(args, "since", None)
    counts = Counter(t["status"] for t in ledger.list_tickets(args.db))
    if getattr(args, "json", False):
        payload = {
            "version": __version__,
            "counts": {
                status: counts.get(status, 0)
                for status in (*STATUSES, *sorted(set(counts) - set(STATUSES)))
            },
            "cost": budget.spent_cny(args.db),
            "cap": budget.cap_cny(),
            "reserve": budget.ticket_reserve_cny(),
            "remaining": budget.remaining_cny(args.db),
            "affordable_calls": budget.affordable_calls(args.db),
        }
        if since:
            payload["since"] = since
            payload["spent_since"] = ledger.spent_since(
                args.db, _since_epoch(since)
            )
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0
    for status in STATUSES:
        print(f"{status}: {counts.get(status, 0)}")
    for status in sorted(set(counts) - set(STATUSES)):
        print(f"{status}: {counts[status]}")
    print(f"cost: ¥{budget.spent_cny(args.db):.2f} / ¥{budget.cap_cny():.2f} "
          f"(reserve ¥{budget.ticket_reserve_cny():.2f}/agent call)")
    if since:
        window = ledger.spent_since(args.db, _since_epoch(since))
        print(f"cost since {since}: ¥{window:.2f}")
    print(f"remaining: ¥{budget.remaining_cny(args.db):.2f}, "
          f"affordable calls: {budget.affordable_calls(args.db)}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    """Print an aligned ticket table filtered by status, severity and paging.
    Arguments: args carries ``db`` plus optional ``status``, ``severity``,
    ``limit`` and ``offset``; severity is matched case-insensitively after
    status filtering. Returns 0 after printing a header and the matching rows.
    """
    limit = getattr(args, "limit", None)
    offset = int(getattr(args, "offset", 0) or 0)
    severity = (getattr(args, "severity", None) or "").upper()
    if severity:
        tickets = ledger.list_tickets(args.db, status=getattr(args, "status", None))
        tickets = [t for t in tickets
                   if (t.get("severity") or "").upper() == severity]
        tickets = tickets[offset:None if limit is None else offset + limit]
    else:
        tickets = ledger.list_tickets(
            args.db, status=getattr(args, "status", None),
            limit=limit, offset=offset)
    columns = (
        ("id", lambda t: t.get("id") or ""),
        ("status", lambda t: t.get("status") or ""),
        ("severity", lambda t: t.get("severity") or ""),
        ("file", lambda t: t.get("file") or ""),
        ("title", lambda t: t.get("title") or ""),
    )
    rows = [[str(get(t)) for _name, get in columns] for t in tickets]
    widths = [len(name) for name, _get in columns]
    for row in rows:
        for i, value in enumerate(row):
            widths[i] = max(widths[i], len(value))
    header = "  ".join(
        name.ljust(widths[i]) for i, (name, _get) in enumerate(columns)
    )
    print(header.rstrip())
    for row in rows:
        line = "  ".join(
            value.ljust(widths[i]) for i, value in enumerate(row)
        )
        print(line.rstrip())
    return 0


def cmd_stale(args: argparse.Namespace) -> int:
    """List open tickets not seen within the given number of days.
    Arguments: args carries ``db`` and optional ``days`` (default 30). Returns 0
    after printing each stale ticket and a summary line, or 2 when ``days`` is
    negative (message printed to stderr).
    """
    days = int(getattr(args, "days", 30))
    if days < 0:
        print(f"night-medic: --days must be >= 0 (got {days})",
              file=sys.stderr)
        return 2
    cutoff = time.time() - days * 86400.0
    stale = [
        ticket for ticket in ledger.list_tickets(args.db, status="open")
        if float(ticket.get("last_seen_at") or 0) <= cutoff
    ]
    for ticket in stale:
        print(f"{ticket.get('id') or ''}  {ticket.get('severity') or ''}  "
              f"{ticket.get('file') or ''}  {ticket.get('title') or ''}")
    print(f"{len(stale)} stale open ticket(s) not seen in {days} day(s)")
    return 0


def _sonar_project_reachable(project_key: str,
                             base_url: str | None = None,
                             timeout: float = SONAR_PROBE_TIMEOUT) -> bool:
    """Tokenless Sonar probe with a short timeout (no Authorization header)."""
    base = (base_url or scout.SONAR_BASE_URL).rstrip("/")
    if urllib.parse.urlparse(base).scheme not in ("http", "https"):
        raise ValueError(f"unsupported Sonar URL scheme: {base}")
    query = urllib.parse.urlencode({"projectKey": project_key})
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        f"{base}/api/qualitygates/project_status?{query}",
        headers={"Accept": "application/json"},
    )
    with urllib.request.urlopen(  # noqa: S310 - scheme checked above
        request, timeout=timeout
    ) as response:
        return 200 <= getattr(response, "status", 200) < 300


def _doctor_worktree(repo: str) -> tuple[str, str]:
    """Check the git worktree; return a (level, detail) result tuple."""
    try:
        proc = fixer.git(repo, "rev-parse", "--is-inside-work-tree")
    except OSError as exc:
        return "FAIL", f"cannot run git: {exc}"
    if proc.returncode == 0 and proc.stdout.strip() == "true":
        return "PASS", f"{repo} is a git worktree"
    detail = (proc.stderr or proc.stdout).strip() or "not a git worktree"
    return "FAIL", f"{repo}: {detail}"


def _doctor_budget() -> tuple[str, str]:
    """Check the budget cap and reserve; return a (level, detail) tuple."""
    try:
        cap = budget.cap_cny()
        reserve = budget.ticket_reserve_cny()
        if reserve > cap:
            raise ValueError(
                f"NM_TICKET_RESERVE_CNY (¥{reserve:.2f}) exceeds NM_BUDGET_CNY "
                f"(¥{cap:.2f}); no agent call could fit under the cap"
            )
    except ValueError as exc:
        return "FAIL", str(exc)
    return "PASS", f"cap ¥{cap:.2f}, reserve ¥{reserve:.2f}"


def _doctor_tirion(raw_cmd: str) -> tuple[str, str]:
    """Check the tirion command; return a (level, detail) result tuple."""
    try:
        tokens = shlex.split(raw_cmd)
    except ValueError:
        tokens = []
    if not tokens:
        return "FAIL", f"TIRION_CMD={raw_cmd!r} has no command"
    if shutil.which(tokens[0]):
        return "PASS", f"{tokens[0]} found on PATH"
    return "FAIL", f"{tokens[0]} not found on PATH"


def _doctor_sonar(project_key: str) -> tuple[str, str]:
    """Check Sonar reachability; return a (level, detail) result tuple."""
    if not project_key:
        return ("WARN", "no project key (--project or SONAR_PROJECT_KEY); "
                        "the gate will block merges unless NM_ALLOW_NO_GATE=1")
    try:
        _sonar_project_reachable(project_key)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return ("WARN", f"project {project_key} not reachable tokenless "
                             f"(HTTP {exc.code}); set SONAR_TOKEN")
        return "FAIL", f"project {project_key} check failed: HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return "FAIL", f"project {project_key} unreachable: {exc}"
    return "PASS", f"project {project_key} reachable (tokenless)"


def cmd_doctor(args: argparse.Namespace) -> int:
    """Preflight a night shift: PASS/WARN/FAIL per check, exit 1 only on FAIL."""
    results = []

    def record(name: str, level: str, detail: str) -> None:
        """Append one doctor check result; returns None.
        Arguments: name is the check name, level is PASS/WARN/FAIL, and detail
        is the human-readable outcome message recorded in ``results``.
        """
        results.append((name, level, detail))

    if shutil.which("git"):
        record("git", "PASS", "git found on PATH")
    else:
        record("git", "FAIL", "git not found on PATH")

    if results[-1][1] == "FAIL":
        record("worktree", "FAIL", "skipped: git is not available")
    else:
        record("worktree", *_doctor_worktree(args.repo))

    try:
        ledger.list_tickets(args.db)
    except (OSError, sqlite3.Error) as exc:
        record("db", "FAIL", f"{args.db} not writable: {exc}")
    else:
        record("db", "PASS", f"{args.db} writable")

    record("budget", *_doctor_budget())

    raw_cmd = getattr(args, "tirion_cmd", None) or os.environ.get(
        "TIRION_CMD", "tirion"
    )
    record("tirion", *_doctor_tirion(raw_cmd))

    project_key = (getattr(args, "project", None)
                   or os.environ.get("SONAR_PROJECT_KEY", ""))
    record("sonar", *_doctor_sonar(project_key))

    for name, level, detail in results:
        print(f"{level} {name}: {detail}")
    return 1 if any(level == "FAIL" for _name, level, _detail in results) else 0


def _run_one(args: argparse.Namespace) -> dict[str, Any]:
    """Fix one ticket and merge if green.

    Returns a dict with ``outcome`` in {idle, budget_exhausted, failed,
    merged} plus ticket/branch/reason details.
    """
    result = fixer.fix_next(
        args.db, repo_dir=args.repo, tirion_cmd=args.tirion_cmd, log=log_event,
        max_attempts=getattr(args, "max_attempts", 3),
    )
    if result is None:
        log_event("run_one.idle")
        return {"outcome": "idle"}
    if not result.get("ok"):
        outcome = (
            "budget_exhausted"
            if result.get("reason") == "budget_exhausted"
            else "failed"
        )
        return {"outcome": outcome, **result}
    gate = gatekeeper.gate_and_merge(
        args.repo,
        result["branch"],
        project_key=args.project or None,
        base_branch=args.base,
        log=log_event,
        gate_timeout=args.gate_timeout,
        gate_interval=args.gate_interval,
    )
    if not gate["ok"]:
        # The fix is committed on its branch but did not merge.  Escalate
        # (not failed/done): a human decides, and the ticket is not lost
        # or silently retried.  The fixer deliberately left it claimed.
        reason = gate.get("reason", "gate failed")
        detail = gate.get("detail")
        note = f"fix committed on {result['branch']} but not merged: {reason}"
        if detail:
            note += f" ({detail})"
        ledger.mark_escalated(args.db, result["ticket"], note)
        log_event("run_one.gate_rejected", ticket=result["ticket"],
                  reason=reason, detail=detail)
        outcome = {"outcome": "failed", "ticket": result["ticket"],
                   "branch": result["branch"], "reason": reason, "gate": True}
        if detail:
            outcome["detail"] = detail
        return outcome
    # Only now -- merge landed -- is the ticket done.
    ledger.mark_done(args.db, result["ticket"],
                     f"merged from {result['branch']}")
    log_event("run_one.merged", ticket=result["ticket"], branch=result["branch"])
    return {"outcome": "merged", "ticket": result["ticket"],
            "branch": result["branch"]}


def cmd_run_one(args: argparse.Namespace) -> int:
    """Fix one claimable ticket and merge it if green; return the exit code.
    Arguments: args carries the ``run-one`` options (db, repo, project, base,
    tirion_cmd, gate timeouts and max_attempts). Returns 0 when idle or merged,
    2 when ``max_attempts`` is below 1, and 1 when the fix failed or the gate
    rejected the merge (with the ticket escalated rather than lost).
    """
    max_attempts = getattr(args, "max_attempts", 3)
    if max_attempts < 1:
        print(f"night-medic: --max-attempts must be >= 1 "
              f"(got {max_attempts})", file=sys.stderr)
        return 2
    outcome = _run_one(args)
    if outcome["outcome"] == "idle":
        print("no claimable tickets")
        return 0
    if outcome["outcome"] == "merged":
        print(f"ticket {outcome['ticket']} fixed and merged from {outcome['branch']}")
        return 0
    if outcome.get("gate"):
        print(f"ticket {outcome['ticket']} fixed on {outcome['branch']} "
              f"but not merged: {outcome['reason']}")
    else:
        print(f"ticket {outcome['ticket']} failed: {outcome.get('reason', 'unknown')}")
    return 1


def _validate_run_loop_limits(args: argparse.Namespace) -> bool:
    """Reject nonsensical loop limits with a clear message (exit 2)."""
    if args.max_tickets < 1:
        print(f"night-medic: --max-tickets must be >= 1 "
              f"(got {args.max_tickets})", file=sys.stderr)
        return False
    if not (args.max_hours > 0):
        print(f"night-medic: --max-hours must be > 0 "
              f"(got {args.max_hours})", file=sys.stderr)
        return False
    if args.max_attempts < 1:
        print(f"night-medic: --max-attempts must be >= 1 "
              f"(got {args.max_attempts})", file=sys.stderr)
        return False
    return True


def _loop_checkpoint(args: argparse.Namespace, processed: int, merged: int,
                     last_checkpoint: float, now: float,
                     checkpoint_interval: float) -> float:
    """Write a checkpoint report when due; return the updated checkpoint time."""
    if not _checkpoint_due(last_checkpoint, now, checkpoint_interval):
        return last_checkpoint
    report_path = chronicler.write_report(
        args.db, args.out, repo_dir=args.repo)
    chronicler.write_html_report(
        args.db, Path(args.out).parent / "morning-report.html")
    log_event("loop.checkpoint", processed=processed, merged=merged,
              spent_cny=round(budget.spent_cny(args.db), 2),
              report=str(report_path))
    return now


def _loop_handle_outcome(outcome: dict[str, Any], processed: int, merged: int
                         ) -> tuple[int, int, str | None]:
    """Account for one run-one outcome; return (processed, merged, stop_reason)."""
    if outcome["outcome"] == "idle":
        return processed, merged, "no_tickets"
    if outcome["outcome"] == "budget_exhausted":
        return processed, merged, "budget_exhausted"
    processed += 1
    if outcome["outcome"] == "merged":
        merged += 1
        print(f"ticket {outcome['ticket']} fixed and merged "
              f"from {outcome['branch']}")
    else:
        print(f"ticket {outcome['ticket']} failed: "
              f"{outcome.get('reason', 'unknown')}")
    return processed, merged, None


def _loop_budget_stop(args: argparse.Namespace, processed: int, merged: int
                      ) -> tuple[list[str], float]:
    """Log a budget-exhausted stop; return (remaining_ids, resume_budget)."""
    remaining = ledger.list_tickets(args.db, status="open")
    remaining_ids = [str(ticket["id"]) for ticket in remaining]
    spent = budget.spent_cny(args.db)
    reserve_total = sum(
        budget.reserve_for_severity(ticket.get("severity"))
        for ticket in remaining
    )
    resume_budget = round(spent + reserve_total, 2)
    log_event("loop.budget_stop",
              remaining=len(remaining_ids), tickets=remaining_ids,
              processed=processed, merged=merged,
              spent_cny=round(spent, 2), cap_cny=budget.cap_cny(),
              resume_budget_cny=resume_budget)
    return remaining_ids, resume_budget


def _loop_finish(args: argparse.Namespace, stop_reason: str, processed: int,
                 merged: int, started: float, remaining_ids: list[str],
                 resume_budget: float | None) -> int:
    """Write the final report, log loop.stop and print; returns 0."""
    report_path = chronicler.write_report(
        args.db, args.out, repo_dir=args.repo)
    chronicler.write_html_report(
        args.db, Path(args.out).parent / "morning-report.html")
    log_event("loop.stop", reason=stop_reason, processed=processed,
              merged=merged,
              elapsed_seconds=round(time.monotonic() - started, 1),
              spent_cny=round(budget.spent_cny(args.db), 2),
              cap_cny=budget.cap_cny(), report=str(report_path))
    print(f"loop stopped ({stop_reason}): {processed} ticket(s) processed, "
          f"{merged} merged, ¥{budget.spent_cny(args.db):.2f} spent; "
          f"report written to {report_path}")
    if stop_reason == "budget_exhausted":
        print(f"remaining tickets: {len(remaining_ids)}"
              + (f" ({', '.join(remaining_ids)})" if remaining_ids else ""))
        print(f"to resume, set NM_BUDGET_CNY={resume_budget:.2f}")
    return 0


def cmd_run_loop(args: argparse.Namespace) -> int:
    """Overnight loop: recover, then run-one until a stop condition hits."""
    if not _validate_run_loop_limits(args):
        return 2
    try:
        checkpoint_interval = _checkpoint_seconds()
    except ValueError as exc:
        print(f"night-medic: {exc}", file=sys.stderr)
        return 2
    started = time.monotonic()
    deadline = started + args.max_hours * 3600
    last_checkpoint = started
    log_event("loop.start", max_tickets=args.max_tickets,
              max_hours=args.max_hours,
              spent_cny=round(budget.spent_cny(args.db), 2),
              cap_cny=budget.cap_cny())
    recovered, _base = _recover(args)
    if recovered:
        print(f"recovered {len(recovered)} expired ticket(s)")

    processed = 0
    merged = 0
    stop_reason = "max_tickets"
    while processed < args.max_tickets:
        if _stop_requested():
            stop_reason = "stop_file"
            break
        now = time.monotonic()
        if now >= deadline:
            stop_reason = "timeout"
            break
        last_checkpoint = _loop_checkpoint(
            args, processed, merged, last_checkpoint, now, checkpoint_interval)
        processed, merged, outcome_stop = _loop_handle_outcome(
            _run_one(args), processed, merged)
        if outcome_stop:
            stop_reason = outcome_stop
            break

    remaining_ids: list[str] = []
    resume_budget: float | None = None
    if stop_reason == "budget_exhausted":
        remaining_ids, resume_budget = _loop_budget_stop(args, processed, merged)
    return _loop_finish(args, stop_reason, processed, merged, started,
                        remaining_ids, resume_budget)


def cmd_report(args: argparse.Namespace) -> int:
    """Write the morning report and log it; returns 0.
    Arguments: args carries ``db``, the markdown output path ``out`` and an
    optional ``html`` path for the self-contained HTML report. Raises OSError
    or sqlite3.Error if a report cannot be written; on success each written
    path is logged and the markdown path is printed.
    """
    path = chronicler.write_report(args.db, args.out, repo_dir=args.repo)
    log_event("report.written", path=str(path))
    html_path = getattr(args, "html", None)
    if html_path:
        written_html = chronicler.write_html_report(args.db, html_path)
        log_event("report.html_written", path=str(written_html))
    print(f"report written to {path}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """Dump all ledger tickets to a JSON backup file and return the exit code.
    Arguments: args carries ``db`` and ``out`` (destination JSON path). Returns 0
    after logging and printing the exported count; raises OSError or ValueError
    from the ledger if the destination cannot be written.
    """
    count = ledger.export_tickets(args.db, args.out)
    log_event("export.done", path=str(args.out), tickets=count)
    print(f"exported {count} ticket(s) to {args.out}")
    return 0


def cmd_vacuum(args: argparse.Namespace) -> int:
    """Compact the ledger database with VACUUM and ANALYZE.
    Arguments: args carries ``db``. Returns 0 after logging and printing the
    before/after byte sizes; raises sqlite3.Error from the ledger on failure.
    """
    before, after = ledger.vacuum(args.db)
    log_event("vacuum.done", before_bytes=before, after_bytes=after)
    print(f"vacuumed {args.db}: before {before} bytes, after {after} bytes")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    """Restore tickets from a JSON backup file into the ledger.
    Arguments: args carries ``db`` and ``in_path`` (source JSON path). Returns 0
    after logging and printing the imported count, or 2 when the file cannot be
    read or parsed (OSError/ValueError printed to stderr).
    """
    try:
        count = ledger.import_tickets(args.db, args.in_path)
    except (OSError, ValueError) as exc:
        print(f"night-medic import failed: {exc}", file=sys.stderr)
        return 2
    log_event("import.done", path=str(args.in_path), tickets=count)
    print(f"imported {count} ticket(s) from {args.in_path}")
    return 0


def _add_run_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", default=os.environ.get("SONAR_PROJECT_KEY", ""))
    parser.add_argument("--tirion-cmd", default=None, help="override TIRION_CMD")
    parser.add_argument(
        "--base", default=None,
        help="base branch (default: main, then master)",
    )
    parser.add_argument("--gate-timeout", type=float, default=300.0)
    parser.add_argument("--gate-interval", type=float, default=15.0)


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser for all night-medic subcommands.
    Arguments: none. Returns a configured ``ArgumentParser`` with shared
    ``--db`` and ``--repo`` options and a required subcommand that sets
    ``func``. Raises ``ValueError``/``SystemExit`` if an environment-derived
    default breaks parser construction or invalid argv is parsed.
    """
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default="night_medic.db", help="SQLite ledger path")
    common.add_argument("--repo", default=".", help="Git repository to operate on")

    parser = argparse.ArgumentParser(
        prog="night-medic", description="Overnight SonarQube remediation loop"
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_scout = sub.add_parser(
        "scout", parents=[common], help="fetch issues into the ledger",
        epilog="Example: night-medic scout --project my-proj --fixture issues.json",
    )
    p_scout.add_argument("--project", default=os.environ.get("SONAR_PROJECT_KEY", ""))
    p_scout.add_argument("--branch", default=None,
                         help="Sonar branch to query "
                              "(default: the project's main branch)")
    p_scout.add_argument("--fixture", default=None,
                         help="fixture JSON used when no project is given")
    p_scout.add_argument("--ruff-file", default=None,
                         help="import `ruff check --output-format json` output")
    p_scout.add_argument("--jsonl-file", default=None,
                         help="import one JSON issue object per line")
    p_scout.add_argument("--sonar", action="store_true",
                         help="force the real SonarQube API (public projects "
                              "work without SONAR_TOKEN)")
    p_scout.add_argument(
        "--min-severity", type=str.upper, choices=scout.SEVERITIES,
        default=None,
        help="only keep issues at or above this severity "
             "(BLOCKER > CRITICAL > MAJOR > MINOR > INFO)")
    p_scout.add_argument(
        "--types", default=None,
        help="comma-separated issue types to keep "
             "(default: CODE_SMELL,BUG,VULNERABILITY)")
    p_scout.set_defaults(func=cmd_scout)

    p_add = sub.add_parser(
        "add-ticket", parents=[common], help="add a ticket to the ledger",
        epilog="Example: night-medic add-ticket --id NM-1 --title 'Fix bug'",
    )
    p_add.add_argument("--id", dest="ticket_id", required=True,
                       help="ticket id")
    p_add.add_argument("--title", required=True, help="ticket title")
    p_add.add_argument("--file", default="")
    p_add.add_argument("--line", type=int, default=0)
    p_add.add_argument("--message", default="")
    p_add.add_argument("--rule", default="")
    p_add.add_argument("--severity", type=str.upper, default="")
    p_add.add_argument("--blocked-by", default="",
                       help="id of the ticket that must be done first")
    p_add.set_defaults(func=cmd_add_ticket)

    p_priority = sub.add_parser("prioritize", parents=[common],
                                help="set a ticket's manual priority override")
    p_priority.add_argument("ticket_id", metavar="id", help="ticket id")
    p_priority.add_argument("level", type=int,
                            help="priority level (higher is claimed first)")
    p_priority.set_defaults(func=cmd_prioritize)

    p_run = sub.add_parser(
        "run-one", parents=[common], help="fix one ticket and merge if green",
        epilog="Example: night-medic run-one --repo . --tirion-cmd 'tirion run'",
    )
    _add_run_options(p_run)
    p_run.add_argument("--max-attempts", type=int, default=3,
                       help="claims before an expired ticket is escalated")
    p_run.set_defaults(func=cmd_run_one)

    p_loop = sub.add_parser(
        "run-loop", parents=[common],
        help="recover, then fix tickets until budget/queue/time runs out",
        epilog="Example: night-medic run-loop --repo . --max-tickets 10 "
               "--out report.md",
    )
    _add_run_options(p_loop)
    p_loop.add_argument("--max-tickets", type=int, default=50)
    p_loop.add_argument("--max-hours", type=float, default=7.0)
    p_loop.add_argument("--max-attempts", type=int, default=3,
                        help="claims before an expired ticket is escalated")
    p_loop.add_argument("--out", default="reports/morning-report.md",
                        help="morning report written when the loop stops")
    p_loop.set_defaults(func=cmd_run_loop)

    p_recover = sub.add_parser(
        "recover", parents=[common],
        help="recover lease-expired tickets, back to base branch",
        epilog="Example: night-medic recover --repo . --base main",
    )
    p_recover.add_argument("--base", default=None,
                           help="base branch (default: main, then master)")
    p_recover.add_argument("--max-attempts", type=int, default=3,
                           help="claims before an expired ticket is escalated")
    p_recover.set_defaults(func=cmd_recover)

    p_retry = sub.add_parser("retry-failed", parents=[common],
                             help="reset failed tickets to open for another attempt")
    p_retry.add_argument("--limit", type=int, default=None,
                         help="maximum number of tickets to reset")
    p_retry.add_argument("--include-escalated", action="store_true",
                         help="also reset escalated tickets to open")
    p_retry.set_defaults(func=cmd_retry_failed)

    p_status = sub.add_parser(
        "status", parents=[common],
        help="ticket counts by status and budget spend",
        epilog="Example: night-medic status --db night_medic.db --json",
    )
    p_status.add_argument(
        "--since", default=None,
        help="also show spend on tickets updated since YYYY-MM-DD (UTC)")
    p_status.add_argument("--json", action="store_true",
                          help="emit status as JSON (including CLI version)")
    p_status.set_defaults(func=cmd_status)

    p_list = sub.add_parser("list", parents=[common],
                              help="list tickets as an aligned table without sqlite3")
    p_list.add_argument("--status", default=None, help="filter by ticket status")
    p_list.add_argument("--severity", type=str.upper, default=None,
                        help="filter by severity (e.g. BLOCKER, CRITICAL, MAJOR)")
    p_list.add_argument("--limit", type=int, default=None,
                        help="maximum number of tickets to list")
    p_list.add_argument("--offset", type=int, default=0,
                        help="number of tickets to skip before listing")
    p_list.set_defaults(func=cmd_list)

    p_stale = sub.add_parser("stale", parents=[common],
                             help="list open tickets not seen recently")
    p_stale.add_argument("--days", type=int, default=30,
                         help="report open tickets not seen in this many days")
    p_stale.set_defaults(func=cmd_stale)

    p_doctor = sub.add_parser(
        "doctor", parents=[common],
        help="preflight a night shift (PASS/WARN/FAIL, exit 1 on FAIL)",
    )
    p_doctor.add_argument("--project", default=os.environ.get("SONAR_PROJECT_KEY", ""))
    p_doctor.add_argument("--tirion-cmd", default=None, help="override TIRION_CMD")
    p_doctor.set_defaults(func=cmd_doctor)

    p_report = sub.add_parser(
        "report", parents=[common], help="write the morning report",
        epilog="Example: night-medic report --out reports/morning-report.md",
    )
    p_report.add_argument("--out", default="reports/morning-report.md")
    p_report.add_argument("--html", default=None,
                          help="also write a self-contained HTML report to PATH")
    p_report.set_defaults(func=cmd_report)

    p_export = sub.add_parser("export", parents=[common],
                              help="dump all tickets to a JSON backup")
    p_export.add_argument("--out", required=True, help="JSON file to write")
    p_export.set_defaults(func=cmd_export)

    p_import = sub.add_parser("import", parents=[common],
                              help="restore tickets from a JSON backup")
    p_import.add_argument("--in", dest="in_path", required=True,
                          help="JSON file to read")
    p_import.set_defaults(func=cmd_import)

    p_vacuum = sub.add_parser("vacuum", parents=[common],
                              help="compact the ledger DB (VACUUM + ANALYZE)")
    p_vacuum.set_defaults(func=cmd_vacuum)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse argv and dispatch the selected subcommand; return its exit code.
    Arguments: argv is an optional argument sequence (defaults to sys.argv).
    Returns the subcommand's integer exit code, or 2 when a ValueError (such as
    invalid budget settings) is caught and printed to stderr. Invalid CLI usage
    exits via argparse's SystemExit before dispatch.
    """
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ValueError as exc:
        # e.g. invalid budget env vars: fail closed with a clear message
        # instead of a traceback or a silently guessed default.
        print(f"night-medic: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
