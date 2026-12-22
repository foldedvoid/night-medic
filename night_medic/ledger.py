"""SQLite ticket ledger with lease-based claiming.

Ticket lifecycle: open -> claimed -> done / failed / escalated.
A claimed ticket whose lease expires (worker crashed or was killed) is
recovered by :func:`recover_expired`: back to ``open`` for another attempt,
or ``escalated`` once it has used up ``max_attempts`` claims.  Each claim
increments ``attempts`` and records the fix branch; agent spend is tracked
per ticket in ``cost_cny`` (see ``budget.py`` for the pre-deduction policy).
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    file TEXT NOT NULL DEFAULT '',
    line INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    rule TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    lease_until REAL,
    note TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    branch TEXT NOT NULL DEFAULT '',
    cost_cny REAL NOT NULL DEFAULT 0,
    actual_cost_cny REAL NOT NULL DEFAULT 0,
    severity TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    blocked_by TEXT NOT NULL DEFAULT '',
    last_seen_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    claimed_at REAL,
    finished_at REAL
)
"""

# Lower is claimed first; unknown severities sort last.
_SEVERITY_RANK_SQL = (
    "CASE UPPER(severity) "
    "WHEN 'BLOCKER' THEN 0 "
    "WHEN 'CRITICAL' THEN 1 "
    "WHEN 'MAJOR' THEN 2 "
    "WHEN 'MINOR' THEN 3 "
    "WHEN 'INFO' THEN 4 "
    "ELSE 5 END, id"
)

# Manual priority overrides severity; higher priority is claimed first.
_CLAIM_ORDER_SQL = f"priority DESC, {_SEVERITY_RANK_SQL}"

# Supports status-filtered reads and lease-expiry scans during claims.
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_tickets_status_lease "
    "ON tickets (status, lease_until)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_status "
    "ON tickets (status)",
)

# Columns added after the first release; applied to pre-existing databases.
_MIGRATIONS = {
    "attempts": "ALTER TABLE tickets ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
    "branch": "ALTER TABLE tickets ADD COLUMN branch TEXT NOT NULL DEFAULT ''",
    "cost_cny": "ALTER TABLE tickets ADD COLUMN cost_cny REAL NOT NULL DEFAULT 0",
    "actual_cost_cny": (
        "ALTER TABLE tickets ADD COLUMN actual_cost_cny REAL NOT NULL DEFAULT 0"
    ),
    "severity": "ALTER TABLE tickets ADD COLUMN severity TEXT NOT NULL DEFAULT ''",
    "priority": "ALTER TABLE tickets ADD COLUMN priority INTEGER NOT NULL DEFAULT 0",
    "blocked_by": "ALTER TABLE tickets ADD COLUMN blocked_by TEXT NOT NULL DEFAULT ''",
    "last_seen_at": (
        "ALTER TABLE tickets ADD COLUMN last_seen_at REAL NOT NULL DEFAULT 0"
    ),
    "created_at": (
        "ALTER TABLE tickets ADD COLUMN created_at REAL NOT NULL DEFAULT 0"
    ),
    "claimed_at": "ALTER TABLE tickets ADD COLUMN claimed_at REAL",
    "finished_at": "ALTER TABLE tickets ADD COLUMN finished_at REAL",
}

_SCHEMA_VERSION_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_version ("
    "migration TEXT PRIMARY KEY, "
    "applied_at REAL NOT NULL)"
)


def _connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL").fetchone()
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(SCHEMA)
    conn.execute(_SCHEMA_VERSION_DDL)
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(tickets)")}
    for column, ddl in _MIGRATIONS.items():
        if column not in existing:
            conn.execute(ddl)
            if column == "created_at":
                # Backfill legacy rows from the only timestamp they had.
                conn.execute("UPDATE tickets SET created_at = updated_at")
        conn.execute(
            "INSERT OR IGNORE INTO schema_version (migration, applied_at) "
            "VALUES (?, ?)",
            (column, time.time()),
        )
    for ddl in _INDEXES:
        conn.execute(ddl)
    conn.commit()
    return conn


def add_ticket(db_path: str | Path, ticket_id: str, title: str, file: str = "",
               line: int = 0, message: str = "", rule: str = "",
               severity: str = "", blocked_by: str = "") -> bool:
    """Insert a ticket idempotently; existing tickets keep their status."""
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO tickets "
            "(id, title, file, line, message, rule, status, updated_at, severity, "
            "blocked_by, last_seen_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)",
            (str(ticket_id), title, file, int(line or 0), message, rule, now,
             severity or "", blocked_by or "", now, now),
        )
        return cur.rowcount > 0


def refresh_open_ticket(db_path: str | Path, ticket_id: str, title: str,
                        file: str = "", line: int = 0, message: str = "",
                        rule: str = "", severity: str = "",
                        blocked_by: str = "") -> bool:
    """Refresh fields of an existing ticket only while it is still open.

    Closed tickets (done/failed/escalated) are never modified or resurrected.
    Returns True when an open ticket was updated.
    """
    with closing(_connect(db_path)) as conn, conn:
        now = time.time()
        cur = conn.execute(
            "UPDATE tickets SET title = ?, file = ?, line = ?, message = ?, "
            "rule = ?, severity = ?, blocked_by = ?, updated_at = ?, "
            "last_seen_at = ? WHERE id = ? AND status = 'open'",
            (title, file, int(line or 0), message, rule, severity or "",
             blocked_by or "", now, now, str(ticket_id)),
        )
        return cur.rowcount > 0


def claim_next(db_path: str | Path, lease_seconds: float = 300.0,
               branch: str | Callable[[str], str] | None = None,
               max_attempts: int = 2) -> dict[str, Any] | None:
    """Atomically claim the oldest open or lease-expired ticket.

    Increments ``attempts``.  ``branch`` optionally records the fix branch:
    either a string, or a callable taking the ticket id and returning the
    branch name (the fixer derives the branch from the id it just claimed).

    Lease-expired tickets that already used ``max_attempts`` claims are
    escalated first, in the same transaction, so a repeatedly crashing
    ticket cannot be reclaimed forever even if nobody calls
    :func:`recover_expired`.
    """
    now = time.time()
    branch_name = None
    with closing(_connect(db_path)) as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE tickets SET status = 'escalated', lease_until = NULL, "
                "note = 'lease expired after ' || attempts || "
                "' attempt(s); escalated', updated_at = ?, finished_at = ? "
                "WHERE status = 'claimed' "
                "AND (lease_until IS NULL OR lease_until <= ?) "
                "AND attempts >= ?",
                (now, now, now, int(max_attempts)),
            )
            row = conn.execute(
                "SELECT * FROM tickets WHERE "  # noqa: S608 - static order fragment, values parameterized
                "(status = 'open' "
                "OR (status='claimed' AND (lease_until IS NULL OR lease_until <= ?))) "
                "AND (blocked_by = '' OR EXISTS (SELECT 1 FROM tickets AS blocker "
                "WHERE blocker.id = tickets.blocked_by AND blocker.status = 'done')) "
                f"ORDER BY {_CLAIM_ORDER_SQL} LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            lease_until = now + float(lease_seconds)
            branch_name = branch(row["id"]) if callable(branch) else branch
            if branch_name:
                conn.execute(
                    "UPDATE tickets SET status = 'claimed', lease_until = ?, "
                    "attempts = attempts + 1, branch = ?, updated_at = ?, "
                    "claimed_at = ? WHERE id = ?",
                    (lease_until, branch_name, now, now, row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE tickets SET status = 'claimed', lease_until = ?, "
                    "attempts = attempts + 1, updated_at = ?, claimed_at = ? "
                    "WHERE id = ?",
                    (lease_until, now, now, row["id"]),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    ticket = dict(row)
    ticket.update(
        status="claimed",
        lease_until=lease_until,
        updated_at=now,
        claimed_at=now,
        attempts=int(row["attempts"] or 0) + 1,
    )
    if branch_name:
        ticket["branch"] = branch_name
    return ticket


def next_claimable(db_path: str | Path, max_attempts: int = 2
                   ) -> dict[str, Any] | None:
    """Ticket that :func:`claim_next` would claim next, without mutating it."""
    now = time.time()
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM tickets WHERE "  # noqa: S608 - static order fragment, values parameterized
            "(status = 'open' "
            "OR (status = 'claimed' AND (lease_until IS NULL OR lease_until <= ?) "
            "AND attempts < ?)) "
            "AND (blocked_by = '' OR EXISTS (SELECT 1 FROM tickets AS blocker "
            "WHERE blocker.id = tickets.blocked_by AND blocker.status = 'done')) "
            f"ORDER BY {_CLAIM_ORDER_SQL} LIMIT 1",
            (now, int(max_attempts)),
        ).fetchone()
    return dict(row) if row is not None else None


def renew_lease(db_path: str | Path, ticket_id: str,
                lease_seconds: float) -> bool:
    """Extend the lease of a claimed ticket (heartbeat); False if not claimed."""
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "UPDATE tickets SET lease_until = ?, updated_at = ? "
            "WHERE id = ? AND status = 'claimed'",
            (now + float(lease_seconds), now, str(ticket_id)),
        )
        return cur.rowcount > 0


def recover_expired(db_path: str | Path, max_attempts: int = 2
                    ) -> list[dict[str, Any]]:
    """Recover claimed tickets whose lease has expired (dead worker).

    Tickets that have already been claimed ``max_attempts`` times are
    ``escalated`` for a human instead of looping forever; the rest go back
    to ``open``.  Returns the recovered tickets (with their new status).
    """
    now = time.time()
    recovered = []
    with closing(_connect(db_path)) as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT * FROM tickets WHERE status = 'claimed' "
                "AND (lease_until IS NULL OR lease_until <= ?) ORDER BY id",
                (now,),
            ).fetchall()
            for row in rows:
                exhausted = int(row["attempts"] or 0) >= int(max_attempts)
                status = "escalated" if exhausted else "open"
                note = (
                    f"lease expired after {row['attempts']} attempt(s); escalated"
                    if exhausted
                    else "lease expired; recovered to open"
                )
                finished_at = now if exhausted else row["finished_at"]
                conn.execute(
                    "UPDATE tickets SET status = ?, lease_until = NULL, "
                    "note = ?, updated_at = ?, finished_at = ? WHERE id = ?",
                    (status, note, now, finished_at, row["id"]),
                )
                ticket = dict(row)
                ticket.update(status=status, lease_until=None, note=note,
                              updated_at=now, finished_at=finished_at)
                recovered.append(ticket)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return recovered


def release(db_path: str | Path, ticket_id: str, note: str = "") -> bool:
    """Return a claimed ticket to ``open`` without counting the attempt.

    Used when no agent actually ran (e.g. budget exhausted before launch),
    so the claim does not burn one of the ticket's attempts.
    """
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "UPDATE tickets SET status = 'open', lease_until = NULL, "
            "attempts = MAX(attempts - 1, 0), note = ?, updated_at = ?, "
            "claimed_at = NULL, finished_at = NULL "
            "WHERE id = ? AND status = 'claimed'",
            (note, now, str(ticket_id)),
        )
        return cur.rowcount > 0


def add_cost(db_path: str | Path, ticket_id: str,
             amount_cny: float) -> float | None:
    """Add spend to a ticket; returns its new total, or None if unknown."""
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "UPDATE tickets SET cost_cny = cost_cny + ?, updated_at = ? WHERE id = ?",
            (float(amount_cny), now, str(ticket_id)),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute(
            "SELECT cost_cny FROM tickets WHERE id = ?", (str(ticket_id),)
        ).fetchone()
        return float(row["cost_cny"])


def add_actual_cost(db_path: str | Path, ticket_id: str,
                    amount_cny: float) -> float | None:
    """Add agent-reported actual spend to a ticket; new total or None."""
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "UPDATE tickets SET actual_cost_cny = actual_cost_cny + ?, "
            "updated_at = ? WHERE id = ?",
            (float(amount_cny), now, str(ticket_id)),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute(
            "SELECT actual_cost_cny FROM tickets WHERE id = ?", (str(ticket_id),)
        ).fetchone()
        return float(row["actual_cost_cny"])


def total_actual_cost(db_path: str | Path) -> float:
    """Total agent-reported actual spend across all tickets, in CNY."""
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(actual_cost_cny), 0) AS total FROM tickets"
        ).fetchone()
    return float(row["total"])


def total_cost(db_path: str | Path) -> float:
    """Total recorded spend across all tickets, in CNY."""
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_cny), 0) AS total FROM tickets"
        ).fetchone()
    return float(row["total"])


def spent_since(db_path: str | Path, since_epoch: float) -> float:
    """Recorded spend on tickets updated at or after ``since_epoch``, in CNY."""
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_cny), 0) AS total FROM tickets "
            "WHERE updated_at >= ?",
            (float(since_epoch),),
        ).fetchone()
    return float(row["total"])


def _finish(db_path: str | Path, ticket_id: str, status: str,
            note: str) -> bool:
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "UPDATE tickets SET status = ?, lease_until = NULL, note = ?, "
            "updated_at = ?, finished_at = ? WHERE id = ?",
            (status, note, now, now, str(ticket_id)),
        )
        return cur.rowcount > 0


def set_priority(db_path: str | Path, ticket_id: str,
                 priority: int) -> bool:
    """Override a ticket's claim priority; higher values are claimed first."""
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "UPDATE tickets SET priority = ?, updated_at = ? WHERE id = ?",
            (int(priority), now, str(ticket_id)),
        )
        return cur.rowcount > 0


def mark_done(db_path: str | Path, ticket_id: str, note: str = "") -> bool:
    """Mark a ticket as done with an optional closing note. Arguments:
    db_path and ticket_id identify the ticket; note is stored in the ticket's
    note column. Clears the lease and sets updated_at and finished_at. Returns
    True when the ticket exists and was updated, False for an unknown id;
    sqlite3 errors propagate to the caller.
    """
    return _finish(db_path, ticket_id, "done", note)


def mark_failed(db_path: str | Path, ticket_id: str, note: str = ""
                ) -> bool:
    """Mark a ticket as failed with an optional closing note. Arguments:
    db_path and ticket_id identify the ticket; note is stored in the ticket's
    note column. Clears the lease and sets updated_at and finished_at. Returns
    True when the ticket exists and was updated, False for an unknown id;
    sqlite3 errors propagate to the caller.
    """
    return _finish(db_path, ticket_id, "failed", note)


def mark_escalated(db_path: str | Path, ticket_id: str, note: str = ""
                   ) -> bool:
    """Park a ticket for a human; it will not be claimed again."""
    return _finish(db_path, ticket_id, "escalated", note)


def retry_failed(db_path: str | Path, limit: int | None = None,
                 include_escalated: bool = False) -> list[dict[str, Any]]:
    """Reset failed (and optionally escalated) tickets to ``open``.

    Attempts are preserved, leases are cleared, and a retry marker is
    appended to each ticket's note.  ``limit`` bounds how many tickets are
    reset in one round.  Returns the tickets that were reset.
    """
    if limit is not None and int(limit) <= 0:
        return []
    statuses = ("failed", "escalated") if include_escalated else ("failed",)
    placeholders = ", ".join("?" for _ in statuses)
    marker = "retry: reset to open"
    now = time.time()
    retried = []
    with closing(_connect(db_path)) as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            sql = (
                f"SELECT * FROM tickets WHERE status IN ({placeholders}) "  # noqa: S608 - placeholder list from fixed statuses
                f"ORDER BY {_CLAIM_ORDER_SQL}"
            )
            params = list(statuses)
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            rows = conn.execute(sql, params).fetchall()
            for row in rows:
                note = f"{row['note']}; {marker}" if row["note"] else marker
                conn.execute(
                    "UPDATE tickets SET status = 'open', lease_until = NULL, "
                    "note = ?, updated_at = ?, claimed_at = NULL, "
                    "finished_at = NULL WHERE id = ?",
                    (note, now, row["id"]),
                )
                ticket = dict(row)
                ticket.update(status="open", lease_until=None, note=note,
                              updated_at=now, claimed_at=None, finished_at=None)
                retried.append(ticket)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return retried


def db_size_bytes(db_path: str | Path) -> int:
    """On-disk size of the ledger DB plus its WAL/SHM sidecars, in bytes."""
    path = Path(db_path)
    total = 0
    for candidate in (
        path,
        path.with_name(path.name + "-wal"),
        path.with_name(path.name + "-shm"),
    ):
        with suppress(OSError):
            total += candidate.stat().st_size
    return total


def vacuum(db_path: str | Path) -> tuple[int, int]:
    """Run VACUUM and ANALYZE; returns (before_bytes, after_bytes)."""
    before = db_size_bytes(db_path)
    with closing(_connect(db_path)) as conn:
        conn.isolation_level = None
        conn.execute("VACUUM")
        conn.execute("ANALYZE")
    return before, db_size_bytes(db_path)


def list_tickets(db_path: str | Path, status: str | None = None,
                 limit: int | None = None, offset: int = 0
                 ) -> list[dict[str, Any]]:
    """List tickets as dicts ordered by id, optionally filtered by status.
    Arguments: db_path is the ledger database; status restricts rows to one
    status when truthy; limit caps the number of rows (None means no cap) and
    offset skips that many rows, malformed values raise ValueError and an
    offset without a limit is passed to SQLite as -1. Returns an empty list
    when no rows match; sqlite3 errors from opening or querying the database
    propagate.
    """
    query = "SELECT * FROM tickets"
    params: list[Any] = []
    if status:
        query += " WHERE status = ?"
        params.append(status)
    query += " ORDER BY id"
    if limit is not None or offset:
        query += " LIMIT ? OFFSET ?"
        params.extend([-1 if limit is None else int(limit), int(offset)])
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(row) for row in rows]


_EXPORT_COLUMNS = (
    "id", "title", "file", "line", "message", "rule", "status",
    "lease_until", "note", "updated_at", "attempts", "branch", "cost_cny",
    "actual_cost_cny", "severity", "priority", "blocked_by", "last_seen_at",
    "created_at", "claimed_at", "finished_at",
)


def export_tickets(db_path: str | Path, out_path: str | Path
                   ) -> int:
    """Write every ticket to ``out_path`` as JSON; returns the ticket count."""
    tickets = list_tickets(db_path)
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(tickets, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return len(tickets)


def _import_record(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw.get("id"):
        raise ValueError("ticket record must be an object with an id")
    lease = raw.get("lease_until")
    return {
        "id": str(raw["id"]),
        "title": str(raw.get("title") or ""),
        "file": str(raw.get("file") or ""),
        "line": int(raw.get("line") or 0),
        "message": str(raw.get("message") or ""),
        "rule": str(raw.get("rule") or ""),
        "status": str(raw.get("status") or "open"),
        "lease_until": None if lease is None else float(lease),
        "note": str(raw.get("note") or ""),
        "updated_at": float(raw.get("updated_at") or 0),
        "attempts": int(raw.get("attempts") or 0),
        "branch": str(raw.get("branch") or ""),
        "cost_cny": float(raw.get("cost_cny") or 0),
        "actual_cost_cny": float(raw.get("actual_cost_cny") or 0),
        "severity": str(raw.get("severity") or ""),
        "priority": int(raw.get("priority") or 0),
        "blocked_by": str(raw.get("blocked_by") or ""),
        "last_seen_at": float(raw.get("last_seen_at") or 0),
        "created_at": float(raw.get("created_at") or 0),
        "claimed_at": (None if raw.get("claimed_at") is None
                       else float(raw["claimed_at"])),
        "finished_at": (None if raw.get("finished_at") is None
                        else float(raw["finished_at"])),
    }


def import_tickets(db_path: str | Path, in_path: str | Path
                   ) -> int:
    """Restore tickets from a JSON export; returns how many were applied.

    Idempotent by id: existing rows are replaced by the imported record, but a
    ``done`` ticket is never downgraded to another status.
    """
    payload = json.loads(Path(in_path).read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError("ticket export must be a JSON list")
    records = [_import_record(raw) for raw in payload]
    placeholders = ", ".join("?" for _ in _EXPORT_COLUMNS)
    assignments = ", ".join(
        f"{column} = excluded.{column}" for column in _EXPORT_COLUMNS if column != "id"
    )
    applied = 0
    with closing(_connect(db_path)) as conn, conn:
        for record in records:
            existing = conn.execute(
                "SELECT status FROM tickets WHERE id = ?", (record["id"],)
            ).fetchone()
            if existing is not None and existing["status"] == "done":
                continue
            conn.execute(
                f"INSERT INTO tickets ({', '.join(_EXPORT_COLUMNS)}) "  # noqa: S608 - fixed column names, values parameterized
                f"VALUES ({placeholders}) "
                f"ON CONFLICT(id) DO UPDATE SET {assignments}",
                [record[column] for column in _EXPORT_COLUMNS],
            )
            applied += 1
    return applied
