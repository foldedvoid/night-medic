"""Write the morning report markdown from the SQLite ledger."""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import budget, ledger


LOG_PATH = Path("logs/run.jsonl")

_EVENT_BUCKETS = {
    "fixer.claimed": "claimed",
    "claimed": "claimed",
    "run_one.merged": "merged",
    "merged": "merged",
    "fixer.failed": "failed",
    "failed": "failed",
}


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ") or "-"


_COST_BAR_WIDTH = 20


def _cost_lines(tickets: Sequence[Mapping[str, Any]],
                actual_spent: float) -> list[str]:
    """Per-ticket cost breakdown sorted by recorded cost descending."""
    recorded = sum(float(t.get("cost_cny") or 0) for t in tickets)
    lines = [
        f"- Reserve vs actual: ¥{recorded:.2f} recorded (reserve) vs "
        f"¥{actual_spent:.2f} actual spend",
    ]
    ordered = sorted(
        tickets,
        key=lambda t: (-float(t.get("cost_cny") or 0), str(t.get("id") or "")),
    )
    if not ordered:
        lines.append("_None._")
        return lines
    max_cost = max(float(t.get("cost_cny") or 0) for t in ordered)
    for ticket in ordered:
        cost = float(ticket.get("cost_cny") or 0)
        width = (round(_COST_BAR_WIDTH * cost / max_cost)
                 if max_cost > 0 else 0)
        bar = "#" * max(0, min(_COST_BAR_WIDTH, width))
        lines.append(f"- {ticket.get('id')}: ¥{cost:.2f} {bar}".rstrip())
    return lines


_ESCALATION_NEXT_STEPS = (
    ("merge_failed", "resolve merge conflict on the fix branch and merge it"),
    ("quality_gate_failed", "fix quality gate failures, then merge the fix branch"),
    ("gate_not_configured", "configure the Sonar gate, then rerun the ticket"),
    ("lease expired", "inspect the fix branch for partial work and retry"),
)


def _escalation_next_step(note: str | None) -> str:
    text = (note or "").lower()
    for reason, step in _ESCALATION_NEXT_STEPS:
        if reason in text:
            return step
    return "inspect branch and note"


def _table(tickets: Sequence[Mapping[str, Any]],
           extra_column: str = "Status", use_note: bool = False,
           next_step: bool = False) -> list[str]:
    headers = ["Ticket", "Title", "File", extra_column, "Attempts", "Cost", "Branch"]
    if next_step:
        headers.append("Next step")
    rows = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for ticket in tickets:
        location = f"{ticket['file']}:{ticket['line']}" if ticket["file"] else "-"
        value = (
            (ticket.get("note") or ticket["status"])
            if use_note
            else ticket["status"]
        )
        attempts = int(ticket.get("attempts") or 0)
        cost = float(ticket.get("cost_cny") or 0)
        branch = ticket.get("branch") or "-"
        cells = [
            ticket["id"], ticket["title"], location, value, attempts,
            f"¥{cost:.2f}", branch,
        ]
        if next_step:
            cells.append(_escalation_next_step(ticket.get("note")))
        rows.append("| " + " | ".join(_cell(cell) for cell in cells) + " |")
    return rows


def _resolve_log_path(log_path: str | Path | None) -> Path:
    if log_path is not None:
        return Path(log_path)
    override = os.environ.get("NM_LOG_PATH")
    return Path(override) if override else LOG_PATH


def _unknown_cost_count(log_path: str | Path | None = None) -> int:
    """Count fixer.actual_cost_unknown events in the run log; never crash."""
    path = _resolve_log_path(log_path)
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return 0
    count = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (isinstance(entry, dict)
                and entry.get("event") == "fixer.actual_cost_unknown"):
            count += 1
    return count


def _parse_hour(raw_ts: Any) -> str | None:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:00 UTC")


def _timeline_entry(line: str) -> dict[str, Any] | None:
    """Decode one log line into a JSON object, or None if unreadable."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    return entry if isinstance(entry, dict) else None


def _timeline_lines(
        log_path: str | Path | None = None) -> list[str]:
    """Bucket claimed/merged/failed log events by hour; never crash."""
    path = _resolve_log_path(log_path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [f"_Timeline unavailable: log not found ({path})._"]
    except OSError as exc:
        return [f"_Timeline unavailable: could not read log ({path}): {exc}._"]
    buckets: dict[str, dict[str, int]] = {}
    skipped = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        entry = _timeline_entry(line)
        if entry is None:
            skipped += 1
            continue
        bucket = _EVENT_BUCKETS.get(entry.get("event"))
        if bucket is None:
            continue
        hour = _parse_hour(entry.get("ts"))
        if hour is None:
            skipped += 1
            continue
        counts = buckets.setdefault(
            hour, {"claimed": 0, "merged": 0, "failed": 0}
        )
        counts[bucket] += 1
    if not buckets:
        if skipped:
            return [
                f"_Timeline unavailable: log is corrupt "
                f"({path}, {skipped} unreadable line(s))._"
            ]
        return [f"_No timeline events logged ({path})._"]
    rows = [
        "| Hour | Claimed | Merged | Failed |",
        "| --- | --- | --- | --- |",
    ]
    for hour in sorted(buckets):
        counts = buckets[hour]
        rows.append(
            f"| {hour} | {counts['claimed']} | {counts['merged']} | "
            f"{counts['failed']} |"
        )
    if skipped:
        rows += ["", f"_Skipped {skipped} unreadable log line(s)._"]
    return rows


def _evidence_lines(
        log_path: str | Path | None = None) -> list[str]:
    """List log evidence paths and event counts; never crash."""
    run_path = _resolve_log_path(log_path)
    shift_path = run_path.parent / "night-shift.jsonl"
    lines = ["## Evidence", ""]
    for label, path, required in (("run", run_path, True),
                                  ("night-shift", shift_path, False)):
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if required:
                lines.append(f"- {label}: `{path}` (not found)")
            continue
        except OSError as exc:
            lines.append(f"- {label}: `{path}` (unreadable: {exc})")
            continue
        events = 0
        unreadable = 0
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                unreadable += 1
                continue
            if isinstance(entry, dict):
                events += 1
            else:
                unreadable += 1
        suffix = f", {unreadable} unreadable line(s)" if unreadable else ""
        lines.append(f"- {label}: `{path}` ({events} event(s){suffix})")
    return lines


_ARCHIVE_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-morning-report\.md$")
_COST_RE = re.compile(r"^[¥￥]?\s*([+-]?\d+(?:\.\d+)?)")


def _parse_summary_fields(text: str) -> dict[str, float]:
    """Extract Fixed/Failed/Escalated/Cost counts from a report summary."""
    fields: dict[str, float] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        label, sep, value = stripped[2:].partition(":")
        if not sep:
            continue
        key = label.strip().lower()
        raw = value.strip()
        if key in ("fixed", "failed", "escalated"):
            if raw.isdigit():
                fields[key] = int(raw)
        elif key == "cost":
            match = _COST_RE.match(raw)
            if match:
                fields[key] = float(match.group(1))
    return fields


def _find_previous_archive(out: Path, today: str) -> Path | None:
    try:
        entries = list(out.parent.glob("*-morning-report.md"))
    except OSError:
        return None
    dated: list[tuple[str, str, Path]] = []
    for entry in entries:
        match = _ARCHIVE_NAME_RE.match(entry.name)
        if match and match.group(1) < today:
            dated.append((match.group(1), entry.name, entry))
    if not dated:
        return None
    dated.sort(key=lambda item: (item[0], item[1]))
    return dated[-1][2]


def _delta_lines(out: Path, today: str,
                 current: Mapping[str, float]) -> list[str] | None:
    previous = _find_previous_archive(out, today)
    if previous is None:
        return None
    try:
        text = previous.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    prev = _parse_summary_fields(text)
    if not prev:
        return None
    lines: list[str] = []
    for key, label in (("fixed", "Fixed"), ("failed", "Failed"),
                       ("escalated", "Escalated")):
        if key not in prev:
            continue
        delta = current[key] - prev[key]
        sign = "+" if delta > 0 else ""
        lines.append(f"- {label}: {sign}{delta} (previous {prev[key]})")
    if "cost" in prev:
        delta = round(current["cost"] - prev["cost"], 2)
        if abs(delta) < 0.005:
            delta = 0.0
        if delta == 0:
            amount = "¥0.00"
        else:
            sign = "+" if delta > 0 else "-"
            amount = f"{sign}¥{abs(delta):.2f}"
        lines.append(f"- Cost: {amount} (previous ¥{prev['cost']:.2f})")
    return lines or None


def next_actions(tickets: Sequence[Mapping[str, Any]], budget_calls: int,
                 now_epoch: float | None = None) -> list[str]:
    """Derive Next actions bullets purely from tickets and budget headroom."""
    now = (datetime.now(timezone.utc).timestamp()
           if now_epoch is None else float(now_epoch))
    escalated = [str(t.get("id")) for t in tickets
                 if t.get("status") == "escalated"]
    retryable = [str(t.get("id")) for t in tickets
                 if t.get("status") == "failed"]
    stale = []
    for ticket in tickets:
        if ticket.get("status") != "claimed":
            continue
        lease = ticket.get("lease_until")
        if lease is None or float(lease) <= now:
            stale.append(str(ticket.get("id")))
    return [
        f"- Escalated: {len(escalated)} ticket(s) need a human"
        + (f" ({', '.join(escalated)})" if escalated else ""),
        f"- Failed retry candidates: {len(retryable)}"
        + (f" ({', '.join(retryable)}); run `night-medic retry-failed`"
           if retryable else ""),
        f"- Budget remaining calls: {max(0, int(budget_calls))}",
        f"- Stale claimed leases: {len(stale)}"
        + (f" ({', '.join(stale)}); run `night-medic recover`"
           if stale else ""),
    ]


def _format_timestamp(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(
        timespec="seconds")


def _shift_window(tickets: Sequence[Mapping[str, Any]]) -> str:
    """Earliest ticket creation to latest finish/update, in UTC; "-" if none."""
    starts = [float(t.get("created_at") or 0) for t in tickets
              if float(t.get("created_at") or 0) > 0]
    ends = [
        float(t.get("finished_at") or t.get("updated_at") or 0)
        for t in tickets
        if float(t.get("finished_at") or t.get("updated_at") or 0) > 0
    ]
    if not starts and not ends:
        return "-"
    start = min(starts) if starts else min(ends)
    end = max(ends) if ends else max(starts)
    return f"{_format_timestamp(start)} to {_format_timestamp(end)}"


def _ticket_json(ticket: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": ticket.get("id"),
        "title": ticket.get("title"),
        "status": ticket.get("status"),
        "file": ticket.get("file") or "",
        "line": ticket.get("line"),
        "note": ticket.get("note") or "",
        "attempts": int(ticket.get("attempts") or 0),
        "cost_cny": float(ticket.get("cost_cny") or 0),
        "actual_cost_cny": float(ticket.get("actual_cost_cny") or 0),
        "branch": ticket.get("branch") or "",
        "created_at": ticket.get("created_at"),
        "claimed_at": ticket.get("claimed_at"),
        "finished_at": ticket.get("finished_at"),
    }


def _recovery_stashes(repo_dir: str | Path) -> list[str]:
    """List night-medic recovery/failed stashes from git; never crash."""
    try:
        proc = subprocess.run(
            ["git", "stash", "list", "--format=%gd%x09%gs"],
            cwd=str(repo_dir), text=True, capture_output=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    stashes: list[str] = []
    for line in proc.stdout.splitlines():
        ref, _, message = line.partition("\t")
        if ("night-medic-recovery-" in message
                or "night-medic-failed-" in message):
            stashes.append(f"{ref}: {message}" if ref else message)
    return stashes


def write_report(db_path: str | Path,
                 out_path: str | Path = "reports/morning-report.md",
                 log_path: str | Path | None = None,
                 repo_dir: str | Path = ".") -> Path:
    """Render fixed/failed/escalated/outstanding tickets and recorded cost."""
    tickets = ledger.list_tickets(db_path)
    fixed = [t for t in tickets if t["status"] == "done"]
    failed = [t for t in tickets if t["status"] == "failed"]
    escalated = [t for t in tickets if t["status"] == "escalated"]
    pending = [
        t for t in tickets if t["status"] not in ("done", "failed", "escalated")
    ]
    spent = ledger.total_cost(db_path)
    actual_spent = ledger.total_actual_cost(db_path)
    unknown_cost = _unknown_cost_count(log_path)
    now = datetime.now(timezone.utc)
    generated_at = now.isoformat(timespec='seconds')
    lines = [
        "# Night Medic morning report",
        "",
        f"Generated: {generated_at}",
        "",
        "## Summary",
        "",
        f"- Fixed: {len(fixed)}",
        f"- Failed: {len(failed)}",
        f"- Escalated: {len(escalated)}",
        f"- Outstanding: {len(pending)}",
        f"- Cost: ¥{spent:.2f} of ¥{budget.cap_cny():.2f} budget "
        f"(¥{budget.ticket_reserve_cny():.2f} pre-deducted per agent call; "
        "conservative, actual spend may be lower)",
        f"- Actual cost: ¥{actual_spent:.2f} (agent-reported)",
        f"- Unknown actual cost: {unknown_cost} ticket(s) "
        f"(actual cost unknown; fixer.actual_cost_unknown events)",
        f"- Shift window: {_shift_window(tickets)}",
        "",
    ]
    lines += ["## Cost", ""]
    lines += _cost_lines(tickets, actual_spent)
    lines += [""]
    delta = _delta_lines(
        Path(out_path), now.strftime("%Y-%m-%d"),
        {"fixed": len(fixed), "failed": len(failed),
         "escalated": len(escalated), "cost": spent},
    )
    if delta:
        lines += ["## Delta", "", *delta, ""]
    lines += ["## Timeline", ""]
    lines += _timeline_lines(log_path)
    lines += [""]
    lines += _evidence_lines(log_path)
    lines += ["", "## Fixed", ""]
    lines += _table(fixed) if fixed else ["_None._"]
    lines += ["", "## Failed", ""]
    lines += (
        _table(failed, extra_column="Note", use_note=True)
        if failed
        else ["_None._"]
    )
    lines += ["", "## Escalated (needs a human)", ""]
    lines += (
        _table(escalated, extra_column="Note", use_note=True, next_step=True)
        if escalated
        else ["_None._"]
    )
    stashes = _recovery_stashes(repo_dir)
    lines += ["", "Recovery stashes (inspect with `git stash list`):"]
    lines += [f"- {stash}" for stash in stashes] if stashes else ["_None._"]
    if pending:
        lines += ["", "## Outstanding", "", *_table(pending)]
    lines += ["", "## Next actions", ""]
    lines += next_actions(tickets, budget.affordable_calls(db_path),
                          now.timestamp())
    total_attempts = sum(int(t.get("attempts") or 0) for t in tickets)
    total_spent = sum(float(t.get("cost_cny") or 0) for t in tickets)
    total_actual = sum(float(t.get("actual_cost_cny") or 0) for t in tickets)
    out = Path(out_path)
    archive = out.parent / f"{now.strftime('%Y-%m-%d')}-morning-report.md"
    json_path = out.parent / "morning-report.json"
    payload = {
        "generated_at": generated_at,
        "summary": {
            "fixed": len(fixed),
            "failed": len(failed),
            "escalated": len(escalated),
            "outstanding": len(pending),
        },
        "cost": {
            "recorded_cny": round(spent, 2),
            "actual_cny": round(actual_spent, 2),
            "actual_cost_unknown": unknown_cost,
            "budget_cny": budget.cap_cny(),
            "ticket_reserve_cny": budget.ticket_reserve_cny(),
        },
        "tickets": {
            "fixed": [_ticket_json(t) for t in fixed],
            "failed": [_ticket_json(t) for t in failed],
            "escalated": [_ticket_json(t) for t in escalated],
            "outstanding": [_ticket_json(t) for t in pending],
        },
    }
    lines += [
        "",
        f"Totals: attempts {total_attempts}, cost ¥{total_spent:.2f}, "
        f"actual cost ¥{total_actual:.2f}",
        f"JSON: {json_path}",
        f"Archive: {archive}",
    ]
    content = "\n".join(lines) + "\n"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(content, encoding="utf-8")
    archive.write_text(content, encoding="utf-8")
    json_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return out


def _html_escape(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _html_table(tickets: Sequence[Mapping[str, Any]],
                extra_column: str = "Status", use_note: bool = False,
                next_step: bool = False) -> str:
    if not tickets:
        return "<p><em>None.</em></p>"
    headers = ["Ticket", "Title", "File", extra_column, "Attempts", "Cost",
               "Branch"]
    if next_step:
        headers.append("Next step")
    rows = ["<table>", "<thead><tr>"
            + "".join(f"<th>{_html_escape(h)}</th>" for h in headers)
            + "</tr></thead>", "<tbody>"]
    for ticket in tickets:
        location = (f"{ticket['file']}:{ticket['line']}"
                    if ticket.get("file") else "-")
        value = ((ticket.get("note") or ticket.get("status"))
                 if use_note else ticket.get("status"))
        cells = [
            ticket.get("id"), ticket.get("title"), location, value,
            int(ticket.get("attempts") or 0),
            f"\u00a5{float(ticket.get('cost_cny') or 0):.2f}",
            ticket.get("branch") or "-",
        ]
        if next_step:
            cells.append(_escalation_next_step(ticket.get("note")))
        rows.append("<tr>" + "".join(
            f"<td>{_html_escape(cell)}</td>" for cell in cells) + "</tr>")
    rows += ["</tbody>", "</table>"]
    return "\n".join(rows)


def write_html_report(
        db_path: str | Path,
        out_path: str | Path = "reports/morning-report.html",
        log_path: str | Path | None = None) -> Path:
    """Render a self-contained HTML morning report with escaped fields."""
    del log_path  # accepted for parity with write_report; not rendered in HTML
    tickets = ledger.list_tickets(db_path)
    fixed = [t for t in tickets if t["status"] == "done"]
    failed = [t for t in tickets if t["status"] == "failed"]
    escalated = [t for t in tickets if t["status"] == "escalated"]
    pending = [
        t for t in tickets if t["status"] not in ("done", "failed", "escalated")
    ]
    spent = ledger.total_cost(db_path)
    actual_spent = ledger.total_actual_cost(db_path)
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cards = [
        ("Fixed", len(fixed)),
        ("Failed", len(failed)),
        ("Escalated", len(escalated)),
        ("Outstanding", len(pending)),
        ("Cost", f"\u00a5{spent:.2f} of \u00a5{budget.cap_cny():.2f}"),
        ("Actual cost", f"\u00a5{actual_spent:.2f}"),
        ("Shift window", _shift_window(tickets)),
    ]
    card_html = "\n".join(
        f'<div class="card"><div class="label">{_html_escape(label)}</div>'
        f'<div class="value">{_html_escape(value)}</div></div>'
        for label, value in cards
    )
    sections = [
        ("Fixed", _html_table(fixed)),
        ("Failed", _html_table(failed, extra_column="Note", use_note=True)),
        ("Escalated (needs a human)",
         _html_table(escalated, extra_column="Note", use_note=True,
                     next_step=True)),
        ("Outstanding", _html_table(pending)),
    ]
    body = "\n".join(
        f"<h2>{_html_escape(title)}</h2>\n{table}"
        for title, table in sections
    )
    document = (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n"
        "<meta charset=\"utf-8\">\n"
        "<title>Night Medic morning report</title>\n"
        "<style>\n"
        "body{font-family:system-ui,sans-serif;margin:2rem;color:#1f2937;}"
        "table{border-collapse:collapse;width:100%;margin:1rem 0;}"
        "th,td{border:1px solid #d1d5db;padding:.4rem .6rem;text-align:left;}"
        "th{background:#f3f4f6;}"
        ".cards{display:flex;flex-wrap:wrap;gap:1rem;margin:1rem 0;}"
        ".card{border:1px solid #d1d5db;border-radius:.5rem;padding:.75rem 1rem;}"
        ".label{font-size:.8rem;color:#6b7280;text-transform:uppercase;}"
        ".value{font-size:1.25rem;font-weight:600;}"
        "</style>\n</head>\n<body>\n"
        "<h1>Night Medic morning report</h1>\n"
        f"<p>Generated: {_html_escape(generated_at)}</p>\n"
        f'<section class="cards">\n{card_html}\n</section>\n'
        f"{body}\n</body>\n</html>\n"
    )
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(document, encoding="utf-8")
    return out
