import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from night_medic import ledger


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


if __name__ == "__main__":
    unittest.main()
