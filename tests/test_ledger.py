import importlib.util
import inspect
import io
import sqlite3
import tempfile
import threading
import time
import typing
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from night_medic import ledger

ROOT = Path(__file__).resolve().parents[1]


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "ledger.db")

    def test_add_is_idempotent_and_lists(self):
        self.assertTrue(ledger.add_ticket(
            self.db, "T-1", "mutable default",
            file="sample_target/calc.py", line=4, message="use None",
        ))
        self.assertFalse(ledger.add_ticket(self.db, "T-1", "duplicate"))
        tickets = ledger.list_tickets(self.db)
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0]["status"], "open")
        self.assertEqual(tickets[0]["title"], "mutable default")
        self.assertEqual(tickets[0]["line"], 4)

    def test_db_size_bytes_sums_existing_sidecars_and_ignores_missing(self):
        self.assertTrue(ledger.add_ticket(self.db, "T-1", "title"))
        path = Path(self.db)
        wal = path.with_name(path.name + "-wal")
        wal.write_bytes(b"x" * 10)
        expected = path.stat().st_size + 10
        self.assertEqual(ledger.db_size_bytes(self.db), expected)
        shm = path.with_name(path.name + "-shm")
        shm.write_bytes(b"y" * 5)
        self.assertEqual(ledger.db_size_bytes(self.db), expected + 5)

    def test_refresh_open_ticket_updates_only_open(self):
        for ticket_id in ("T-1", "T-2"):
            ledger.add_ticket(self.db, ticket_id, "old", file="old.py", line=1)
        ledger.mark_done(self.db, "T-2")
        self.assertTrue(ledger.refresh_open_ticket(
            self.db, "T-1", "new", file="new.py", line=9,
            message="m", rule="r", severity="MAJOR"))
        self.assertFalse(ledger.refresh_open_ticket(
            self.db, "T-2", "new", file="new.py", line=9))
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["T-1"]["title"], "new")
        self.assertEqual(tickets["T-1"]["file"], "new.py")
        self.assertEqual(tickets["T-1"]["line"], 9)
        self.assertEqual(tickets["T-1"]["message"], "m")
        self.assertEqual(tickets["T-1"]["rule"], "r")
        self.assertEqual(tickets["T-1"]["severity"], "MAJOR")
        self.assertEqual(tickets["T-2"]["title"], "old")
        self.assertEqual(tickets["T-2"]["status"], "done")

    def test_add_and_refresh_record_last_seen_at(self):
        ledger.add_ticket(self.db, "T-1", "old")
        before = time.time()
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertGreaterEqual(tickets["T-1"]["last_seen_at"], before - 5)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tickets SET last_seen_at = 1.0 WHERE id = 'T-1'")
        self.assertTrue(ledger.refresh_open_ticket(self.db, "T-1", "new"))
        refreshed = {t["id"]: t for t in ledger.list_tickets(self.db)}["T-1"]
        self.assertGreater(refreshed["last_seen_at"], 1.0)

    def test_last_seen_at_migration_adds_column_to_old_db(self):
        old_db = str(Path(self.tmp.name) / "old_seen.db")
        with sqlite3.connect(old_db) as conn:
            conn.execute(
                "CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT NOT NULL,"
                " file TEXT NOT NULL DEFAULT '', line INTEGER NOT NULL DEFAULT 0,"
                " message TEXT NOT NULL DEFAULT '', rule TEXT NOT NULL DEFAULT '',"
                " status TEXT NOT NULL DEFAULT 'open', lease_until REAL,"
                " note TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO tickets (id, title, status, updated_at)"
                " VALUES ('OLD-1', 'legacy', 'open', 0)"
            )
        tickets = {t["id"]: t for t in ledger.list_tickets(old_db)}
        self.assertEqual(tickets["OLD-1"]["last_seen_at"], 0)
        self.assertTrue(ledger.add_ticket(old_db, "NEW-1", "new"))
        rows = {t["id"]: t for t in ledger.list_tickets(old_db)}
        self.assertEqual(rows["OLD-1"]["last_seen_at"], 0)
        self.assertGreater(rows["NEW-1"]["last_seen_at"], 0)

    def test_timestamp_migration_backfills_created_at_from_updated_at(self):
        old_db = str(Path(self.tmp.name) / "old_timestamps.db")
        with sqlite3.connect(old_db) as conn:
            conn.execute(
                "CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT NOT NULL,"
                " file TEXT NOT NULL DEFAULT '', line INTEGER NOT NULL DEFAULT 0,"
                " message TEXT NOT NULL DEFAULT '', rule TEXT NOT NULL DEFAULT '',"
                " status TEXT NOT NULL DEFAULT 'open', lease_until REAL,"
                " note TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO tickets (id, title, status, updated_at)"
                " VALUES ('OLD-1', 'legacy', 'open', 1234.5)"
            )
        old = ledger.list_tickets(old_db)[0]
        self.assertEqual(old["created_at"], 1234.5)
        self.assertIsNone(old["claimed_at"])
        self.assertIsNone(old["finished_at"])

    def test_lifecycle_sets_created_claimed_and_finished_timestamps(self):
        before = time.time()
        ledger.add_ticket(self.db, "T-1", "timed")
        created = ledger.list_tickets(self.db)[0]
        self.assertGreaterEqual(created["created_at"], before - 5)
        self.assertIsNone(created["claimed_at"])
        self.assertIsNone(created["finished_at"])

        claimed = ledger.claim_next(self.db, lease_seconds=30)
        self.assertIsNotNone(claimed["claimed_at"])
        self.assertIsNone(claimed["finished_at"])
        stored = ledger.list_tickets(self.db)[0]
        self.assertEqual(stored["claimed_at"], claimed["claimed_at"])
        self.assertIsNone(stored["finished_at"])

        self.assertTrue(ledger.mark_done(self.db, "T-1", note="fixed"))
        finished = ledger.list_tickets(self.db)[0]
        self.assertIsNotNone(finished["finished_at"])
        self.assertGreaterEqual(finished["finished_at"],
                                finished["claimed_at"])
        self.assertGreaterEqual(finished["claimed_at"],
                                finished["created_at"])

    def test_claim_sets_lease_and_blocks_second_claim(self):
        ledger.add_ticket(self.db, "T-1", "first")
        before = time.time()
        claimed = ledger.claim_next(self.db, lease_seconds=60)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], "T-1")
        self.assertEqual(claimed["status"], "claimed")
        self.assertGreaterEqual(claimed["lease_until"], before + 60)
        claimed_rows = ledger.list_tickets(self.db, status="claimed")
        self.assertEqual(len(claimed_rows), 1)
        self.assertIsNone(ledger.claim_next(self.db, lease_seconds=60))

    def test_expired_lease_is_reclaimed(self):
        ledger.add_ticket(self.db, "T-1", "first")
        first = ledger.claim_next(self.db, lease_seconds=30)
        self.assertEqual(first["id"], "T-1")
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE tickets SET lease_until = ? WHERE id = ?",
                (time.time() - 5, "T-1"),
            )
        reclaimed = ledger.claim_next(self.db, lease_seconds=30)
        self.assertEqual(reclaimed["id"], "T-1")
        self.assertGreater(reclaimed["lease_until"], first["lease_until"])

    def test_claim_order_and_empty_queue(self):
        self.assertIsNone(ledger.claim_next(self.db))
        ledger.add_ticket(self.db, "T-2", "second")
        ledger.add_ticket(self.db, "T-1", "first")
        self.assertEqual(ledger.claim_next(self.db)["id"], "T-1")
        self.assertEqual(ledger.claim_next(self.db)["id"], "T-2")
        self.assertIsNone(ledger.claim_next(self.db))

    def test_blocked_ticket_not_claimed_until_blocker_done(self):
        ledger.add_ticket(self.db, "T-1", "blocker")
        ledger.add_ticket(self.db, "T-2", "blocked", blocked_by="T-1")
        self.assertEqual(ledger.next_claimable(self.db)["id"], "T-1")
        self.assertEqual(ledger.claim_next(self.db)["id"], "T-1")
        self.assertIsNone(ledger.claim_next(self.db))
        self.assertIsNone(ledger.next_claimable(self.db))
        ledger.mark_done(self.db, "T-1")
        self.assertEqual(ledger.next_claimable(self.db)["id"], "T-2")
        claimed = ledger.claim_next(self.db)
        self.assertEqual(claimed["id"], "T-2")
        self.assertEqual(claimed["blocked_by"], "T-1")

    def test_mark_done_releases_lease_and_sticks(self):
        ledger.add_ticket(self.db, "T-1", "first")
        ledger.claim_next(self.db)
        self.assertTrue(ledger.mark_done(self.db, "T-1", note="fixed"))
        done = ledger.list_tickets(self.db, status="done")
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["status"], "done")
        self.assertIsNone(done[0]["lease_until"])
        self.assertEqual(done[0]["note"], "fixed")
        self.assertIsNone(ledger.claim_next(self.db))
        self.assertFalse(ledger.mark_done(self.db, "missing"))

    def test_mark_failed(self):
        ledger.add_ticket(self.db, "T-1", "first")
        ledger.claim_next(self.db)
        self.assertTrue(ledger.mark_failed(self.db, "T-1", note="tests failed"))
        failed = ledger.list_tickets(self.db, status="failed")
        self.assertEqual(failed[0]["status"], "failed")
        self.assertEqual(failed[0]["note"], "tests failed")
        self.assertIsNone(failed[0]["lease_until"])
        self.assertIsNone(ledger.claim_next(self.db))

    def test_severity_migration_adds_column_to_old_db(self):
        old_db = str(Path(self.tmp.name) / "old.db")
        with sqlite3.connect(old_db) as conn:
            conn.execute(
                "CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT NOT NULL,"
                " file TEXT NOT NULL DEFAULT '', line INTEGER NOT NULL DEFAULT 0,"
                " message TEXT NOT NULL DEFAULT '', rule TEXT NOT NULL DEFAULT '',"
                " status TEXT NOT NULL DEFAULT 'open', lease_until REAL,"
                " note TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO tickets (id, title, status, updated_at)"
                " VALUES ('OLD-1', 'legacy', 'open', 0)"
            )
        tickets = ledger.list_tickets(old_db)
        self.assertEqual(tickets[0]["severity"], "")
        self.assertTrue(ledger.add_ticket(old_db, "NEW-1", "new", severity="MAJOR"))
        rows = {t["id"]: t for t in ledger.list_tickets(old_db)}
        self.assertEqual(rows["OLD-1"]["severity"], "")
        self.assertEqual(rows["NEW-1"]["severity"], "MAJOR")

    def test_schema_version_records_each_migration_once(self):
        ledger.add_ticket(self.db, "T-1", "first")
    
        def read_versions():
            with sqlite3.connect(self.db) as conn:
                return conn.execute(
                    "SELECT migration, applied_at FROM schema_version"
                ).fetchall()
    
        versions = read_versions()
        self.assertEqual(
            {name for name, _ in versions}, set(ledger._MIGRATIONS)
        )
        self.assertEqual(len(versions), len(ledger._MIGRATIONS))
        for _, applied_at in versions:
            self.assertGreater(applied_at, 0)
        ledger.list_tickets(self.db)
        ledger.list_tickets(self.db)
        self.assertEqual(read_versions(), versions)
    
    def test_schema_version_migrates_old_db(self):
        old_db = str(Path(self.tmp.name) / "old_versioned.db")
        with sqlite3.connect(old_db) as conn:
            conn.execute(
                "CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT NOT NULL,"
                " file TEXT NOT NULL DEFAULT '', line INTEGER NOT NULL DEFAULT 0,"
                " message TEXT NOT NULL DEFAULT '', rule TEXT NOT NULL DEFAULT '',"
                " status TEXT NOT NULL DEFAULT 'open', lease_until REAL,"
                " note TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO tickets (id, title, status, updated_at)"
                " VALUES ('OLD-1', 'legacy', 'open', 0)"
            )
        tickets = ledger.list_tickets(old_db)
        self.assertEqual(tickets[0]["severity"], "")
        with sqlite3.connect(old_db) as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(tickets)")
            }
            versions = conn.execute(
                "SELECT migration, applied_at FROM schema_version"
            ).fetchall()
        self.assertTrue(set(ledger._MIGRATIONS).issubset(columns))
        self.assertEqual(
            {name for name, _ in versions}, set(ledger._MIGRATIONS)
        )
        self.assertEqual(len(versions), len(ledger._MIGRATIONS))
        for _, applied_at in versions:
            self.assertGreater(applied_at, 0)
    
    def test_blocked_by_migration_adds_column_to_old_db(self):
        old_db = str(Path(self.tmp.name) / "old_blocked.db")
        with sqlite3.connect(old_db) as conn:
            conn.execute(
                "CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT NOT NULL,"
                " file TEXT NOT NULL DEFAULT '', line INTEGER NOT NULL DEFAULT 0,"
                " message TEXT NOT NULL DEFAULT '', rule TEXT NOT NULL DEFAULT '',"
                " status TEXT NOT NULL DEFAULT 'open', lease_until REAL,"
                " note TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO tickets (id, title, status, updated_at)"
                " VALUES ('OLD-1', 'legacy', 'open', 0)"
            )
        tickets = ledger.list_tickets(old_db)
        self.assertEqual(tickets[0]["blocked_by"], "")
        self.assertTrue(ledger.add_ticket(old_db, "NEW-1", "new",
                                          blocked_by="OLD-1"))
        rows = {t["id"]: t for t in ledger.list_tickets(old_db)}
        self.assertEqual(rows["OLD-1"]["blocked_by"], "")
        self.assertEqual(rows["NEW-1"]["blocked_by"], "OLD-1")

    def test_retry_failed_resets_only_failed_and_preserves_attempts(self):
        ledger.add_ticket(self.db, "T-1", "fails")
        ledger.add_ticket(self.db, "T-2", "fixed")
        ledger.add_ticket(self.db, "T-3", "still open")
        ledger.claim_next(self.db)
        ledger.mark_failed(self.db, "T-1", note="tests failed")
        ledger.mark_done(self.db, "T-2", note="merged")
        retried = ledger.retry_failed(self.db)
        self.assertEqual([t["id"] for t in retried], ["T-1"])
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["T-1"]["status"], "open")
        self.assertEqual(tickets["T-1"]["attempts"], 1)
        self.assertIsNone(tickets["T-1"]["lease_until"])
        self.assertIn("tests failed", tickets["T-1"]["note"])
        self.assertIn("retry", tickets["T-1"]["note"].lower())
        self.assertEqual(tickets["T-2"]["status"], "done")
        self.assertEqual(tickets["T-2"]["note"], "merged")
        self.assertEqual(tickets["T-3"]["status"], "open")

    def test_retry_failed_escalated_only_with_flag(self):
        ledger.add_ticket(self.db, "T-1", "escalated")
        ledger.add_ticket(self.db, "T-2", "failed")
        ledger.mark_escalated(self.db, "T-1", note="manual")
        ledger.mark_failed(self.db, "T-2", note="boom")
        retried = ledger.retry_failed(self.db)
        self.assertEqual([t["id"] for t in retried], ["T-2"])
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["T-1"]["status"], "escalated")
        self.assertEqual(tickets["T-2"]["status"], "open")
        retried = ledger.retry_failed(self.db, include_escalated=True)
        self.assertEqual([t["id"] for t in retried], ["T-1"])
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["T-1"]["status"], "open")
        self.assertIn("retry", tickets["T-1"]["note"].lower())

    def test_retry_failed_limit_is_honored(self):
        for ticket_id in ("T-1", "T-2", "T-3"):
            ledger.add_ticket(self.db, ticket_id, "failed")
            ledger.mark_failed(self.db, ticket_id, note="boom")
        retried = ledger.retry_failed(self.db, limit=2)
        self.assertEqual(len(retried), 2)
        failed = ledger.list_tickets(self.db, status="failed")
        self.assertEqual(len(failed), 1)
        self.assertEqual(len(ledger.list_tickets(self.db, status="open")), 2)
        self.assertEqual(ledger.retry_failed(self.db, limit=0), [])

    def test_retry_failed_rolls_back_transaction_on_error(self):
        ledger.add_ticket(self.db, "T-1", "failed")
        ledger.mark_failed(self.db, "T-1", note="boom")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "CREATE TRIGGER fail_retry BEFORE UPDATE ON tickets "
                "WHEN OLD.status = 'failed' "
                "BEGIN SELECT RAISE(ABORT, 'retry failed'); END"
            )
        with self.assertRaises(sqlite3.DatabaseError):
            ledger.retry_failed(self.db)
        tickets = ledger.list_tickets(self.db)
        self.assertEqual(tickets[0]["status"], "failed")
        self.assertEqual(tickets[0]["note"], "boom")

    def test_connect_enables_wal_busy_timeout_and_status_index(self):
        ledger.add_ticket(self.db, "T-1", "first")
        with sqlite3.connect(self.db) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            indexes = {
                row[1] for row in conn.execute("PRAGMA index_list(tickets)")
            }
            columns = [
                row[2]
                for row in conn.execute(
                    "PRAGMA index_info(idx_tickets_status_lease)")
            ]
        self.assertEqual(mode.lower(), "wal")
        self.assertIn("idx_tickets_status_lease", indexes)
        self.assertEqual(columns, ["status", "lease_until"])

    def test_connect_creates_status_index(self):
        ledger.add_ticket(self.db, "T-1", "first")
        with sqlite3.connect(self.db) as conn:
            indexes = {
                row[1] for row in conn.execute("PRAGMA index_list(tickets)")
            }
            columns = [
                row[2]
                for row in conn.execute(
                    "PRAGMA index_info(idx_tickets_status)")
            ]
        self.assertIn("idx_tickets_status", indexes)
        self.assertEqual(columns, ["status"])

    def test_spent_since_windows_by_updated_at(self):
        ledger.add_ticket(self.db, "T-1", "old")
        ledger.add_ticket(self.db, "T-2", "recent")
        ledger.add_cost(self.db, "T-1", 1.00)
        ledger.add_cost(self.db, "T-2", 2.50)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tickets SET updated_at = 100.0 WHERE id = 'T-1'")
            conn.execute("UPDATE tickets SET updated_at = 200.0 WHERE id = 'T-2'")
        self.assertEqual(ledger.spent_since(self.db, 0.0), 3.5)
        self.assertEqual(ledger.spent_since(self.db, 150.0), 2.5)
        self.assertEqual(ledger.spent_since(self.db, 200.0), 2.5)
        self.assertEqual(ledger.spent_since(self.db, 201.0), 0.0)

    def test_claim_orders_by_severity_rank_then_id(self):
        ledger.add_ticket(self.db, "NM-10", "info", severity="INFO")
        ledger.add_ticket(self.db, "NM-2", "blocker", severity="BLOCKER")
        ledger.add_ticket(self.db, "NM-3", "unknown", severity="")
        ledger.add_ticket(self.db, "NM-1", "major", severity="MAJOR")
        ledger.add_ticket(self.db, "NM-4", "blocker too", severity="BLOCKER")
        ledger.add_ticket(self.db, "NM-5", "minor", severity="MINOR")
        ledger.add_ticket(self.db, "NM-6", "critical", severity="CRITICAL")
        claimed = []
        while True:
            ticket = ledger.claim_next(self.db)
            if ticket is None:
                break
            claimed.append(ticket["id"])
        self.assertEqual(
            claimed, ["NM-2", "NM-4", "NM-6", "NM-1", "NM-5", "NM-10", "NM-3"]
        )

    def test_priority_migration_defaults_to_zero(self):
        old_db = str(Path(self.tmp.name) / "old_priority.db")
        with sqlite3.connect(old_db) as conn:
            conn.execute(
                "CREATE TABLE tickets (id TEXT PRIMARY KEY, title TEXT NOT NULL,"
                " file TEXT NOT NULL DEFAULT '', line INTEGER NOT NULL DEFAULT 0,"
                " message TEXT NOT NULL DEFAULT '', rule TEXT NOT NULL DEFAULT '',"
                " status TEXT NOT NULL DEFAULT 'open', lease_until REAL,"
                " note TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO tickets (id, title, status, updated_at)"
                " VALUES ('OLD-1', 'legacy', 'open', 0)"
            )
        tickets = ledger.list_tickets(old_db)
        self.assertEqual(tickets[0]["priority"], 0)

    def test_claim_orders_by_priority_before_severity(self):
        ledger.add_ticket(self.db, "NM-1", "blocker", severity="BLOCKER")
        ledger.add_ticket(self.db, "NM-2", "info", severity="INFO")
        self.assertTrue(ledger.set_priority(self.db, "NM-2", 5))
        self.assertEqual(ledger.next_claimable(self.db)["id"], "NM-2")
        self.assertEqual(ledger.claim_next(self.db)["id"], "NM-2")
        self.assertEqual(ledger.claim_next(self.db)["id"], "NM-1")
        self.assertFalse(ledger.set_priority(self.db, "missing", 1))

    def test_export_import_round_trip_preserves_state(self):
        ledger.add_ticket(self.db, "T-1", "done one", file="a.py", line=3,
                          message="m", rule="r", severity="MAJOR")
        ledger.set_priority(self.db, "T-1", 7)
        ledger.add_ticket(self.db, "T-2", "open one")
        ledger.claim_next(self.db, branch="fix/T-1")
        ledger.add_cost(self.db, "T-1", 1.5)
        ledger.add_actual_cost(self.db, "T-1", 0.75)
        ledger.mark_done(self.db, "T-1", note="merged")
        export_path = str(Path(self.tmp.name) / "tickets.json")
        self.assertEqual(ledger.export_tickets(self.db, export_path), 2)

        restored_db = str(Path(self.tmp.name) / "restored.db")
        self.assertEqual(ledger.import_tickets(restored_db, export_path), 2)
        original = {t["id"]: t for t in ledger.list_tickets(self.db)}
        restored = {t["id"]: t for t in ledger.list_tickets(restored_db)}
        self.assertEqual(restored, original)
        self.assertEqual(restored["T-1"]["status"], "done")
        self.assertEqual(restored["T-1"]["attempts"], 1)
        self.assertEqual(restored["T-1"]["cost_cny"], 1.5)
        self.assertEqual(restored["T-1"]["actual_cost_cny"], 0.75)
        self.assertEqual(restored["T-1"]["branch"], "fix/T-1")

    def test_import_is_idempotent_and_never_downgrades_done(self):
        export_path = str(Path(self.tmp.name) / "tickets.json")
        ledger.add_ticket(self.db, "T-1", "done one")
        ledger.mark_done(self.db, "T-1", note="merged")
        ledger.export_tickets(self.db, export_path)

        restored_db = str(Path(self.tmp.name) / "restored.db")
        self.assertEqual(ledger.import_tickets(restored_db, export_path), 1)
        self.assertEqual(ledger.import_tickets(restored_db, export_path), 0)
        restored = ledger.list_tickets(restored_db)
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["status"], "done")

        # A stale export claiming the done ticket is still open must not win.
        stale = [dict(restored[0], status="open")]
        Path(export_path).write_text(__import__("json").dumps(stale), encoding="utf-8")
        ledger.import_tickets(restored_db, export_path)
        after = ledger.list_tickets(restored_db)
        self.assertEqual(after[0]["status"], "done")
        self.assertEqual(after[0]["note"], "merged")

    def test_vacuum_compacts_and_analyzes(self):
        ledger.add_ticket(self.db, "T-1", "keep")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE bloat (id INTEGER PRIMARY KEY, body TEXT)")
            conn.executemany(
                "INSERT INTO bloat (body) VALUES (?)",
                [("x" * 2000,) for _ in range(200)],
            )
            conn.execute("DELETE FROM bloat")
            conn.execute("DROP TABLE bloat")
        before, after = ledger.vacuum(self.db)
        self.assertLess(after, before)
        with sqlite3.connect(self.db) as conn:
            stat1 = conn.execute(
                "SELECT name FROM sqlite_master WHERE name = 'sqlite_stat1'"
            ).fetchone()
        self.assertIsNotNone(stat1)
        self.assertEqual(
            [t["id"] for t in ledger.list_tickets(self.db)], ["T-1"]
        )

    def test_import_rejects_bad_payload(self):
        bad_path = str(Path(self.tmp.name) / "bad.json")
        Path(bad_path).write_text('{"id": "T-1"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            ledger.import_tickets(self.db, bad_path)
        Path(bad_path).write_text('[{"title": "no id"}]', encoding="utf-8")
        with self.assertRaises(ValueError):
            ledger.import_tickets(self.db, bad_path)

    def test_list_tickets_limit_and_offset_use_deterministic_order(self):
        for ticket_id in ("T-2", "T-1", "T-3"):
            ledger.add_ticket(self.db, ticket_id, "ticket")
        self.assertEqual(
            [t["id"] for t in ledger.list_tickets(self.db)],
            ["T-1", "T-2", "T-3"],
        )
        self.assertEqual(
            [t["id"] for t in ledger.list_tickets(self.db, limit=2)],
            ["T-1", "T-2"],
        )
        self.assertEqual(
            [t["id"] for t in ledger.list_tickets(self.db, limit=1, offset=1)],
            ["T-2"],
        )
        self.assertEqual(
            [t["id"] for t in ledger.list_tickets(self.db, offset=5)],
            [],
        )
        ledger.mark_done(self.db, "T-2")
        self.assertEqual(
            [t["id"] for t in ledger.list_tickets(self.db, status="open",
                                                     limit=1, offset=1)],
            ["T-3"],
        )

    def test_every_function_is_fully_type_annotated(self):
        functions = [
            obj for name, obj in inspect.getmembers(ledger, inspect.isfunction)
            if obj.__module__ == ledger.__name__
        ]
        self.assertTrue(functions)
        for func in functions:
            with self.subTest(func=func.__name__):
                hints = typing.get_type_hints(func)
                self.assertIn("return", hints)
                self.assertIsNot(hints["return"], typing.Any)
                for param in inspect.signature(func).parameters.values():
                    if param.name in ("self", "cls"):
                        continue
                    self.assertIn(param.name, hints)
                    self.assertIsNot(param.annotation, inspect.Parameter.empty)

    def test_claim_next_is_atomic_under_concurrent_claims(self):
        ticket_ids = [f"NM-{i}" for i in range(20)]
        for ticket_id in ticket_ids:
            self.assertTrue(ledger.add_ticket(self.db, ticket_id, "concurrent"))

        thread_count = 8
        barrier = threading.Barrier(thread_count)
        claimed = []
        errors = []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait(timeout=10)
                while True:
                    ticket = ledger.claim_next(self.db)
                    if ticket is None:
                        return
                    with lock:
                        claimed.append(ticket["id"])
            except Exception as exc:  # pragma: no cover - failure diagnostic
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(thread_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(sorted(claimed), sorted(ticket_ids))
        self.assertEqual(len(claimed), len(set(claimed)))
        stored = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(stored.keys(), set(ticket_ids))
        for ticket_id in ticket_ids:
            self.assertEqual(stored[ticket_id]["status"], "claimed")
            self.assertEqual(stored[ticket_id]["attempts"], 1)

    def test_claim_next_accepts_callable_branch(self):
        ledger.add_ticket(self.db, "T-1", "first")
        claimed = ledger.claim_next(
            self.db,
            lease_seconds=60,
            branch=lambda ticket_id: f"fix/{ticket_id}",
        )
        self.assertEqual(claimed["branch"], "fix/T-1")
        stored = ledger.list_tickets(self.db)
        self.assertEqual(stored[0]["branch"], "fix/T-1")


class FindingsScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "ledger.db")
        spec = importlib.util.spec_from_file_location(
            "findings_script", ROOT / "scripts" / "findings.py")
        self.findings = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.findings)
        self.findings.DB = Path(self.db)

    def test_main_handles_empty_ledger_with_clear_message(self):
        out = io.StringIO()
        with mock.patch.object(self.findings, "coverage_findings") as cov, \
                mock.patch.object(self.findings, "todo_findings") as todo, \
                mock.patch.object(self.findings, "docstring_findings") as docs, \
                redirect_stdout(out):
            code = self.findings.main()
        self.assertEqual(code, 0)
        self.assertIn("ledger is empty", out.getvalue())
        cov.assert_not_called()
        todo.assert_not_called()
        docs.assert_not_called()
        self.assertEqual(ledger.list_tickets(self.db), [])

    def test_coverage_findings_logs_reason_and_returns_empty(self):
        err = io.StringIO()
        with mock.patch.object(self.findings.subprocess, "run",
                               side_effect=RuntimeError("No module named coverage")), \
                redirect_stderr(err):
            result = self.findings.coverage_findings()
        self.assertEqual(result, [])
        self.assertIn("coverage_findings failed", err.getvalue())
        self.assertIn("No module named coverage", err.getvalue())

    def test_docstring_findings_scans_scripts_directory(self):
        root = Path(self.tmp.name) / "root"
        (root / "scripts").mkdir(parents=True)
        (root / "scripts" / "sample.py").write_text(
            'def documented():\n    """Doc."""\n\n'
            "def missing():\n    pass\n", encoding="utf-8")
        with mock.patch.object(self.findings, "ROOT", root):
            result = self.findings.docstring_findings()
        self.assertEqual(len(result), 1)
        title, file, line, message = result[0]
        self.assertEqual(title, "Document public functions in scripts/sample.py")
        self.assertEqual(file, "scripts/sample.py")
        self.assertEqual(line, 1)
        self.assertIn("missing", message)

    def test_docstring_findings_exclude_findings_script(self):
        result = self.findings.docstring_findings()
        self.assertNotIn("scripts/findings.py", [f[1] for f in result])

    def test_main_still_adds_follow_on_ticket_for_populated_ledger(self):
        ledger.add_ticket(self.db, "NM-201", "existing")
        out = io.StringIO()
        finding = ("Document public functions in x", "x.py", 1, "msg")
        with mock.patch.object(self.findings, "coverage_findings",
                               return_value=[]), \
                mock.patch.object(self.findings, "todo_findings",
                                  return_value=[]), \
                mock.patch.object(self.findings, "docstring_findings",
                                  return_value=[finding]), \
                redirect_stdout(out):
            code = self.findings.main()
        self.assertEqual(code, 0)
        self.assertIn("findings: 1 ticket(s) added", out.getvalue())
        ids = [t["id"] for t in ledger.list_tickets(self.db)]
        self.assertEqual(ids, ["NM-201", "NM-202"])

    def test_main_skips_findings_matching_open_tickets_by_title_and_file(self):
        ledger.add_ticket(self.db, "NM-201", "Document public functions in x",
                          file="x.py")
        out = io.StringIO()
        duplicate = ("Document public functions in x", "x.py", 1, "msg")
        fresh = ("Document public functions in x", "y.py", 1, "msg")
        with mock.patch.object(self.findings, "coverage_findings",
                               return_value=[]), \
                mock.patch.object(self.findings, "todo_findings",
                                  return_value=[]), \
                mock.patch.object(self.findings, "docstring_findings",
                                  return_value=[duplicate, fresh]), \
                redirect_stdout(out):
            code = self.findings.main()
        self.assertEqual(code, 0)
        self.assertIn("findings: 1 ticket(s) added", out.getvalue())
        tickets = ledger.list_tickets(self.db)
        self.assertEqual([t["id"] for t in tickets], ["NM-201", "NM-202"])
        self.assertEqual(tickets[1]["file"], "y.py")


if __name__ == "__main__":
    unittest.main()
