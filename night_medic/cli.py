"""Command-line interface for Night Medic."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import budget, chronicler, fixer, gatekeeper, ledger, scout

LOG_PATH = Path("logs/run.jsonl")
STATUSES = ("open", "claimed", "done", "failed", "escalated")


def log_event(event, **fields):
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": event,
        **fields,
    }
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
    return entry


def cmd_scout(args):
    try:
        issues = scout.fetch_issues(
            project_key=args.project or None,
            fixture_path=args.fixture,
            force_sonar=args.sonar,
        )
    except ValueError as exc:
        print(f"scout: {exc}", file=sys.stderr)
        return 2
    added = 0
    for issue in issues:
        if ledger.add_ticket(
            args.db, issue["id"], issue["title"], file=issue["file"],
            line=issue["line"], message=issue["message"], rule=issue.get("rule", ""),
        ):
            added += 1
    source = "sonar" if (args.sonar or args.project) else "fixture"
    log_event("scout.done", project=args.project, source=source,
              found=len(issues), added=added)
    print(f"scouted {len(issues)} issue(s) from {source}, added {added} new ticket(s)")
    return 0


def _recover(args):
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
        message = f"night-medic-recovery-{stamp}"
        stash = fixer.git(args.repo, "stash", "push", "-u", "-m", message)
        stash_ok = stash.returncode == 0
        if stash_ok:
            stash_ref = message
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


def cmd_recover(args):
    recovered, base = _recover(args)
    for ticket in recovered:
        print(f"recovered {ticket['id']}: -> {ticket['status']} "
              f"(attempts={ticket['attempts']})")
    print(f"{len(recovered)} ticket(s) recovered; repo on {base}")
    return 0


def cmd_status(args):
    counts = Counter(t["status"] for t in ledger.list_tickets(args.db))
    for status in STATUSES:
        print(f"{status}: {counts.get(status, 0)}")
    for status in sorted(set(counts) - set(STATUSES)):
        print(f"{status}: {counts[status]}")
    print(f"cost: ¥{budget.spent_cny(args.db):.2f} / ¥{budget.cap_cny():.2f} "
          f"(reserve ¥{budget.ticket_reserve_cny():.2f}/agent call)")
    return 0


def _run_one(args):
    """Fix one ticket and merge if green.

    Returns a dict with ``outcome`` in {idle, budget_exhausted, failed,
    merged} plus ticket/branch/reason details.
    """
    result = fixer.fix_next(
        args.db, repo_dir=args.repo, tirion_cmd=args.tirion_cmd, log=log_event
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
        ledger.mark_escalated(
            args.db, result["ticket"],
            f"fix committed on {result['branch']} but not merged: {reason}",
        )
        log_event("run_one.gate_rejected", ticket=result["ticket"], reason=reason)
        return {"outcome": "failed", "ticket": result["ticket"],
                "branch": result["branch"], "reason": reason, "gate": True}
    # Only now -- merge landed -- is the ticket done.
    ledger.mark_done(args.db, result["ticket"],
                     f"merged from {result['branch']}")
    log_event("run_one.merged", ticket=result["ticket"], branch=result["branch"])
    return {"outcome": "merged", "ticket": result["ticket"],
            "branch": result["branch"]}


def cmd_run_one(args):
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


def cmd_run_loop(args):
    """Overnight loop: recover, then run-one until a stop condition hits."""
    started = time.monotonic()
    deadline = started + args.max_hours * 3600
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
        if time.monotonic() >= deadline:
            stop_reason = "timeout"
            break
        outcome = _run_one(args)
        if outcome["outcome"] == "idle":
            stop_reason = "no_tickets"
            break
        if outcome["outcome"] == "budget_exhausted":
            stop_reason = "budget_exhausted"
            break
        processed += 1
        if outcome["outcome"] == "merged":
            merged += 1
            print(f"ticket {outcome['ticket']} fixed and merged "
                  f"from {outcome['branch']}")
        else:
            print(f"ticket {outcome['ticket']} failed: "
                  f"{outcome.get('reason', 'unknown')}")

    report_path = chronicler.write_report(args.db, args.out)
    log_event("loop.stop", reason=stop_reason, processed=processed,
              merged=merged,
              elapsed_seconds=round(time.monotonic() - started, 1),
              spent_cny=round(budget.spent_cny(args.db), 2),
              cap_cny=budget.cap_cny(), report=str(report_path))
    print(f"loop stopped ({stop_reason}): {processed} ticket(s) processed, "
          f"{merged} merged, ¥{budget.spent_cny(args.db):.2f} spent; "
          f"report written to {report_path}")
    return 0


def cmd_report(args):
    path = chronicler.write_report(args.db, args.out)
    log_event("report.written", path=str(path))
    print(f"report written to {path}")
    return 0


def _add_run_options(parser):
    parser.add_argument("--project", default=os.environ.get("SONAR_PROJECT_KEY", ""))
    parser.add_argument("--tirion-cmd", default=None, help="override TIRION_CMD")
    parser.add_argument("--base", default=None, help="base branch (default: main, then master)")
    parser.add_argument("--gate-timeout", type=float, default=300.0)
    parser.add_argument("--gate-interval", type=float, default=15.0)


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default="night_medic.db", help="SQLite ledger path")
    common.add_argument("--repo", default=".", help="Git repository to operate on")

    parser = argparse.ArgumentParser(
        prog="night-medic", description="Overnight SonarQube remediation loop"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scout = sub.add_parser("scout", parents=[common], help="fetch issues into the ledger")
    p_scout.add_argument("--project", default=os.environ.get("SONAR_PROJECT_KEY", ""))
    p_scout.add_argument("--fixture", default=None,
                         help="fixture JSON used when no project is given")
    p_scout.add_argument("--sonar", action="store_true",
                         help="force the real SonarQube API (public projects "
                              "work without SONAR_TOKEN)")
    p_scout.set_defaults(func=cmd_scout)

    p_run = sub.add_parser("run-one", parents=[common], help="fix one ticket and merge if green")
    _add_run_options(p_run)
    p_run.set_defaults(func=cmd_run_one)

    p_loop = sub.add_parser("run-loop", parents=[common],
                            help="recover, then fix tickets until budget/queue/time runs out")
    _add_run_options(p_loop)
    p_loop.add_argument("--max-tickets", type=int, default=50)
    p_loop.add_argument("--max-hours", type=float, default=7.0)
    p_loop.add_argument("--max-attempts", type=int, default=2,
                        help="claims before an expired ticket is escalated")
    p_loop.add_argument("--out", default="reports/morning-report.md",
                        help="morning report written when the loop stops")
    p_loop.set_defaults(func=cmd_run_loop)

    p_recover = sub.add_parser("recover", parents=[common],
                               help="recover lease-expired tickets, back to base branch")
    p_recover.add_argument("--base", default=None,
                           help="base branch (default: main, then master)")
    p_recover.add_argument("--max-attempts", type=int, default=2,
                           help="claims before an expired ticket is escalated")
    p_recover.set_defaults(func=cmd_recover)

    p_status = sub.add_parser("status", parents=[common],
                              help="ticket counts by status and budget spend")
    p_status.set_defaults(func=cmd_status)

    p_report = sub.add_parser("report", parents=[common], help="write the morning report")
    p_report.add_argument("--out", default="reports/morning-report.md")
    p_report.set_defaults(func=cmd_report)
    return parser


def main(argv=None):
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
