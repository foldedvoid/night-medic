"""Write the morning report markdown from the SQLite ledger."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from . import budget, ledger


def _cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ") or "-"


def _table(tickets, extra_column="Status", use_note=False):
    rows = [
        f"| Ticket | Title | File | {extra_column} |",
        "| --- | --- | --- | --- |",
    ]
    for ticket in tickets:
        location = f"{ticket['file']}:{ticket['line']}" if ticket["file"] else "-"
        value = (ticket.get("note") or ticket["status"]) if use_note else ticket["status"]
        rows.append(
            f"| {_cell(ticket['id'])} | {_cell(ticket['title'])} | "
            f"{_cell(location)} | {_cell(value)} |"
        )
    return rows


def write_report(db_path, out_path="reports/morning-report.md"):
    """Render fixed/failed/escalated/outstanding tickets and recorded cost."""
    tickets = ledger.list_tickets(db_path)
    fixed = [t for t in tickets if t["status"] == "done"]
    failed = [t for t in tickets if t["status"] == "failed"]
    escalated = [t for t in tickets if t["status"] == "escalated"]
    pending = [
        t for t in tickets if t["status"] not in ("done", "failed", "escalated")
    ]
    spent = ledger.total_cost(db_path)
    lines = [
        "# Night Medic morning report",
        "",
        f"Generated: {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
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
        "",
        "## Fixed",
        "",
    ]
    lines += _table(fixed) if fixed else ["_None._"]
    lines += ["", "## Failed", ""]
    lines += _table(failed, extra_column="Note", use_note=True) if failed else ["_None._"]
    lines += ["", "## Escalated (needs a human)", ""]
    lines += (
        _table(escalated, extra_column="Note", use_note=True)
        if escalated
        else ["_None._"]
    )
    if pending:
        lines += ["", "## Outstanding", ""] + _table(pending)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out
