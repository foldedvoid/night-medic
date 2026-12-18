"""SQLite ticket ledger with lease-based claiming.

Ticket lifecycle: open -> claimed -> done / failed / escalated.
A claimed ticket whose lease expires (worker crashed or was killed) is
recovered by :func:`recover_expired`: back to ``open`` for another attempt,
or ``escalated`` once it has used up ``max_attempts`` claims.  Each claim
increments ``attempts`` and records the fix branch; agent spend is tracked
per ticket in ``cost_cny`` (see ``budget.py`` for the pre-deduction policy).
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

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
    cost_cny REAL NOT NULL DEFAULT 0
)
"""

# Columns added after the first release; applied to pre-existing databases.
_MIGRATIONS = {
    "attempts": "ALTER TABLE tickets ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
    "branch": "ALTER TABLE tickets ADD COLUMN branch TEXT NOT NULL DEFAULT ''",
    "cost_cny": "ALTER TABLE tickets ADD COLUMN cost_cny REAL NOT NULL DEFAULT 0",
}


def _connect(db_path):
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(tickets)")}
    for column, ddl in _MIGRATIONS.items():
        if column not in existing:
            conn.execute(ddl)
    conn.commit()
    return conn


def add_ticket(db_path, ticket_id, title, file="", line=0, message="", rule=""):
    """Insert a ticket idempotently; existing tickets keep their status."""
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO tickets "
            "(id, title, file, line, message, rule, status, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'open', ?)",
            (str(ticket_id), title, file, int(line or 0), message, rule, now),
        )
        return cur.rowcount > 0


def claim_next(db_path, lease_seconds=300.0, branch=None, max_attempts=2):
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
                "' attempt(s); escalated', updated_at = ? "
                "WHERE status = 'claimed' "
                "AND (lease_until IS NULL OR lease_until <= ?) "
                "AND attempts >= ?",
                (now, now, int(max_attempts)),
            )
            row = conn.execute(
                "SELECT * FROM tickets WHERE status = 'open' "
                "OR (status = 'claimed' AND (lease_until IS NULL OR lease_until <= ?)) "
                "ORDER BY id LIMIT 1",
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
                    "attempts = attempts + 1, branch = ?, updated_at = ? WHERE id = ?",
                    (lease_until, branch_name, now, row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE tickets SET status = 'claimed', lease_until = ?, "
                    "attempts = attempts + 1, updated_at = ? WHERE id = ?",
                    (lease_until, now, row["id"]),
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
        attempts=int(row["attempts"] or 0) + 1,
    )
    if branch_name:
        ticket["branch"] = branch_name
    return ticket


def renew_lease(db_path, ticket_id, lease_seconds):
    """Extend the lease of a claimed ticket (heartbeat); False if not claimed."""
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "UPDATE tickets SET lease_until = ?, updated_at = ? "
            "WHERE id = ? AND status = 'claimed'",
            (now + float(lease_seconds), now, str(ticket_id)),
        )
        return cur.rowcount > 0


def recover_expired(db_path, max_attempts=2):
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
                conn.execute(
                    "UPDATE tickets SET status = ?, lease_until = NULL, "
                    "note = ?, updated_at = ? WHERE id = ?",
                    (status, note, now, row["id"]),
                )
                ticket = dict(row)
                ticket.update(status=status, lease_until=None, note=note, updated_at=now)
                recovered.append(ticket)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return recovered


def release(db_path, ticket_id, note=""):
    """Return a claimed ticket to ``open`` without counting the attempt.

    Used when no agent actually ran (e.g. budget exhausted before launch),
    so the claim does not burn one of the ticket's attempts.
    """
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "UPDATE tickets SET status = 'open', lease_until = NULL, "
            "attempts = MAX(attempts - 1, 0), note = ?, updated_at = ? "
            "WHERE id = ? AND status = 'claimed'",
            (note, now, str(ticket_id)),
        )
        return cur.rowcount > 0


def add_cost(db_path, ticket_id, amount_cny):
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


def total_cost(db_path):
    """Total recorded spend across all tickets, in CNY."""
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_cny), 0) AS total FROM tickets"
        ).fetchone()
    return float(row["total"])


def _finish(db_path, ticket_id, status, note):
    now = time.time()
    with closing(_connect(db_path)) as conn, conn:
        cur = conn.execute(
            "UPDATE tickets SET status = ?, lease_until = NULL, note = ?, updated_at = ? "
            "WHERE id = ?",
            (status, note, now, str(ticket_id)),
        )
        return cur.rowcount > 0


def mark_done(db_path, ticket_id, note=""):
    return _finish(db_path, ticket_id, "done", note)


def mark_failed(db_path, ticket_id, note=""):
    return _finish(db_path, ticket_id, "failed", note)


def mark_escalated(db_path, ticket_id, note=""):
    """Park a ticket for a human; it will not be claimed again."""
    return _finish(db_path, ticket_id, "escalated", note)


def list_tickets(db_path, status=None):
    with closing(_connect(db_path)) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM tickets WHERE status = ? ORDER BY id", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM tickets ORDER BY id").fetchall()
    return [dict(row) for row in rows]
