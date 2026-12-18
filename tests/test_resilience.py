"""Resilience tests: crash recovery, budget breaker, scout paging, gate."""
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from night_medic import budget, chronicler, cli, fixer, gatekeeper, ledger, scout


def expire_lease(db, ticket_id):
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE tickets SET lease_until = ? WHERE id = ?",
            (time.time() - 5, ticket_id),
        )


class LedgerRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "ledger.db")
        ledger.add_ticket(self.db, "T-1", "first")

    def test_claim_counts_attempts_and_records_branch(self):
        claimed = ledger.claim_next(self.db, branch=fixer.branch_name)
        self.assertEqual(claimed["attempts"], 1)
        self.assertEqual(claimed["branch"], "fix/T-1")
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["branch"], "fix/T-1")

    def test_recover_expired_returns_to_open_then_escalates(self):
        ledger.claim_next(self.db, lease_seconds=30)
        expire_lease(self.db, "T-1")
        recovered = ledger.recover_expired(self.db, max_attempts=2)
        self.assertEqual([t["status"] for t in recovered], ["open"])
        self.assertIsNone(recovered[0]["lease_until"])

        # Second claim burns the last attempt; expiry now escalates.
        claimed = ledger.claim_next(self.db, lease_seconds=30)
        self.assertEqual(claimed["attempts"], 2)
        expire_lease(self.db, "T-1")
        recovered = ledger.recover_expired(self.db, max_attempts=2)
        self.assertEqual([t["status"] for t in recovered], ["escalated"])
        self.assertIsNone(ledger.claim_next(self.db))

    def test_claim_next_escalates_exhausted_expired_ticket(self):
        ledger.add_ticket(self.db, "T-2", "second")
        ledger.claim_next(self.db, lease_seconds=30)          # T-1, attempt 1
        expire_lease(self.db, "T-1")
        claimed = ledger.claim_next(self.db, lease_seconds=30)  # T-1, attempt 2
        self.assertEqual((claimed["id"], claimed["attempts"]), ("T-1", 2))
        expire_lease(self.db, "T-1")
        # Exhausted: escalated inside claim_next, next ticket claimed instead
        # of retrying T-1 forever.
        claimed = ledger.claim_next(self.db, lease_seconds=30)
        self.assertEqual(claimed["id"], "T-2")
        rows = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(rows["T-1"]["status"], "escalated")
        self.assertIsNone(rows["T-1"]["lease_until"])

    def test_recover_ignores_live_lease(self):
        ledger.claim_next(self.db, lease_seconds=600)
        self.assertEqual(ledger.recover_expired(self.db), [])
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "claimed")

    def test_renew_lease_extends_only_claimed(self):
        claimed = ledger.claim_next(self.db, lease_seconds=30)
        self.assertTrue(ledger.renew_lease(self.db, "T-1", 900))
        row = ledger.list_tickets(self.db)[0]
        self.assertGreater(row["lease_until"], claimed["lease_until"] + 800)
        ledger.mark_done(self.db, "T-1")
        self.assertFalse(ledger.renew_lease(self.db, "T-1", 900))

    def test_release_returns_open_without_burning_attempt(self):
        ledger.claim_next(self.db)
        self.assertTrue(ledger.release(self.db, "T-1", "budget"))
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["attempts"], 0)
        self.assertIsNone(row["lease_until"])

    def test_cost_accounting_and_escalated(self):
        self.assertEqual(ledger.total_cost(self.db), 0.0)
        self.assertEqual(ledger.add_cost(self.db, "T-1", 0.5), 0.5)
        self.assertEqual(ledger.add_cost(self.db, "T-1", 0.5), 1.0)
        self.assertIsNone(ledger.add_cost(self.db, "missing", 1.0))
        self.assertEqual(ledger.total_cost(self.db), 1.0)
        self.assertTrue(ledger.mark_escalated(self.db, "T-1", "needs human"))
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "escalated")

    def test_migration_adds_columns_to_old_db(self):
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
        claimed = ledger.claim_next(old_db, branch="fix/OLD-1")
        self.assertEqual(claimed["attempts"], 1)
        self.assertEqual(claimed["branch"], "fix/OLD-1")
        self.assertEqual(claimed["cost_cny"], 0)


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "ledger.db")
        ledger.add_ticket(self.db, "T-1", "first")

    def test_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NM_BUDGET_CNY", None)
            os.environ.pop("NM_TICKET_RESERVE_CNY", None)
            self.assertEqual(budget.cap_cny(), 28.0)
            self.assertEqual(budget.ticket_reserve_cny(), 0.50)

    def test_can_afford_trips_at_cap(self):
        env = {"NM_BUDGET_CNY": "1.00", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            self.assertTrue(budget.can_afford(self.db))   # 0 + 0.5 <= 1
            ledger.add_cost(self.db, "T-1", 0.5)
            self.assertTrue(budget.can_afford(self.db))   # 0.5 + 0.5 <= 1
            ledger.add_cost(self.db, "T-1", 0.5)
            self.assertFalse(budget.can_afford(self.db))  # 1.0 + 0.5 > 1

    def test_invalid_env_fails_closed(self):
        # Invalid / negative / zero must raise, never silently default.
        for name, func in (("NM_BUDGET_CNY", budget.cap_cny),
                           ("NM_TICKET_RESERVE_CNY", budget.ticket_reserve_cny)):
            for raw in ("lots", "-1", "0", "nan", "inf"):
                with mock.patch.dict(os.environ, {name: raw}):
                    with self.assertRaises(ValueError, msg=f"{name}={raw}"):
                        func()


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def sonar_page(page, total, count):
    issues = [
        {
            "key": f"ISSUE-{page}-{i}",
            "rule": "python:S1",
            "component": "proj:app.py",
            "line": i + 1,
            "message": "smell",
        }
        for i in range(count)
    ]
    payload = {
        "paging": {"pageIndex": page, "pageSize": 100, "total": total},
        "issues": issues,
    }
    return FakeResponse(json.dumps(payload).encode("utf-8"))


class ScoutTests(unittest.TestCase):
    def test_pagination_fetches_all_pages_without_auth_header(self):
        requests = []
        pages = [sonar_page(1, 150, 100), sonar_page(2, 150, 50)]

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            return pages.pop(0)

        with mock.patch.object(scout.urllib.request, "urlopen", fake_urlopen):
            issues = scout.fetch_issues(project_key="proj", token="")
        self.assertEqual(len(issues), 150)
        self.assertEqual(len(requests), 2)
        for page, request in enumerate(requests, start=1):
            query = urllib.parse.parse_qs(
                urllib.parse.urlparse(request.full_url).query
            )
            self.assertEqual(query["p"], [str(page)])
            self.assertEqual(query["ps"], ["100"])
            self.assertNotIn("Authorization", request.headers)

    def test_auth_header_sent_with_token(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            return sonar_page(1, 1, 1)

        with mock.patch.object(scout.urllib.request, "urlopen", fake_urlopen):
            issues = scout.fetch_issues(project_key="proj", token="sekret")
        self.assertEqual(len(issues), 1)
        self.assertEqual(requests[0].headers.get("Authorization"), "Bearer sekret")

    def test_fixture_only_without_project_and_not_forced(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SONAR_TOKEN", None)
            issues = scout.fetch_issues()
        self.assertTrue(issues)  # default fixture
        with self.assertRaises(ValueError):
            scout.fetch_issues(token="", force_sonar=True)


class GatekeeperTests(unittest.TestCase):
    def test_no_token_no_gate_unless_opted_in(self):
        env = {}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("SONAR_TOKEN", None)
            os.environ.pop("NM_ALLOW_NO_GATE", None)
            self.assertFalse(gatekeeper.quality_gate_ok(project_key="proj"))
            os.environ["NM_ALLOW_NO_GATE"] = "1"
            self.assertTrue(gatekeeper.quality_gate_ok(project_key="proj"))

    def test_gate_and_merge_reason_gate_not_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A passing test so run_tests is green under pytest or unittest.
            Path(tmp, "test_ok.py").write_text(
                "import unittest\n\n\n"
                "class OkTests(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SONAR_TOKEN", None)
                os.environ.pop("NM_ALLOW_NO_GATE", None)
                result = gatekeeper.gate_and_merge(tmp, "fix/T-1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "gate_not_configured")

    def test_none_status_polls_to_timeout_and_blocks(self):
        clock = {"now": 0.0}

        def fake_now():
            return clock["now"]

        def fake_sleep(seconds):
            clock["now"] += seconds

        with mock.patch.object(
            gatekeeper, "quality_gate_status", return_value="NONE"
        ):
            ok = gatekeeper.quality_gate_ok(
                project_key="proj", token="sekret", timeout=30, interval=15,
                sleep=fake_sleep, now=fake_now,
            )
        self.assertFalse(ok)
        self.assertGreaterEqual(clock["now"], 30)


class FixerResilienceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = str(root / "ledger.db")
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.email", "medic@example.invalid")
        self.git("config", "user.name", "Night Medic")
        (self.repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "test_app.py").write_text(
            "import unittest\n\n\n"
            "class AppTests(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        self.git("add", "-A")
        self.git("commit", "-m", "initial")
        # Fake agent: appends a line to app.py, ignores --prompt.
        self.agent = root / "fake_agent.py"
        self.agent.write_text(
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n",
            encoding="utf-8",
        )
        self.tirion_cmd = f"{sys.executable} {self.agent}"
        ledger.add_ticket(self.db, "T-1", "smell", file="app.py", line=1)

    def git(self, *args):
        proc = subprocess.run(
            ["git", *args], cwd=self.repo, text=True, capture_output=True
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_existing_fix_branch_is_reused(self):
        self.git("branch", "fix/T-1")  # left behind by a crashed attempt
        env = {"NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            result = fixer.fix_next(self.db, repo_dir=self.repo,
                                    tirion_cmd=self.tirion_cmd)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["branch"], "fix/T-1")
        row = ledger.list_tickets(self.db)[0]
        # Committed is not done: done is recorded only after the gate
        # merge lands (cli._run_one); until then the ticket stays claimed.
        self.assertEqual(row["status"], "claimed")
        self.assertEqual(row["branch"], "fix/T-1")
        self.assertEqual(row["cost_cny"], budget.ticket_reserve_cny())

    def test_budget_exhausted_releases_ticket_to_open(self):
        env = {"NM_BUDGET_CNY": "0.10", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            result = fixer.fix_next(self.db, repo_dir=self.repo,
                                    tirion_cmd=self.tirion_cmd)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "budget_exhausted")
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["cost_cny"], 0)


    def test_branch_checkout_failure_charges_nothing(self):
        # fix/T-1 carries a different app.py; a dirty local edit then makes
        # checkout fail. The reserve is pre-deducted only after checkout,
        # so the ticket must not be charged.
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.git("commit", "-am", "branch change")
        self.git("checkout", "main")
        (self.repo / "app.py").write_text("VALUE = 3  # dirty\n", encoding="utf-8")
        env = {"NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            result = fixer.fix_next(self.db, repo_dir=self.repo,
                                    tirion_cmd=self.tirion_cmd)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["reason"], "branch_failed")
        self.assertEqual(ledger.list_tickets(self.db)[0]["cost_cny"], 0)



class CliGateOutcomeTests(unittest.TestCase):
    """done only after merge lands; gate failure escalates, never drops."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = str(root / "ledger.db")
        ledger.add_ticket(self.db, "T-1", "smell")
        ledger.claim_next(self.db, branch="fix/T-1")  # fixer left it claimed
        self.args = SimpleNamespace(
            db=self.db, repo=str(root), tirion_cmd=None, project="",
            base=None, gate_timeout=1, gate_interval=0.1,
        )
        patcher = mock.patch.object(cli, "LOG_PATH", root / "run.jsonl")
        patcher.start()
        self.addCleanup(patcher.stop)
        fixed = {"ticket": "T-1", "ok": True, "branch": "fix/T-1"}
        p = mock.patch.object(cli.fixer, "fix_next", return_value=fixed)
        p.start(); self.addCleanup(p.stop)

    def _run_with_gate(self, gate_result):
        with mock.patch.object(cli.gatekeeper, "gate_and_merge",
                               return_value=gate_result):
            return cli._run_one(self.args)

    def test_gate_merge_success_marks_done(self):
        outcome = self._run_with_gate({"ok": True, "reason": "merged"})
        self.assertEqual(outcome["outcome"], "merged")
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "done")
        self.assertIsNone(row["lease_until"])

    def test_gate_failure_escalates_not_done_or_failed(self):
        outcome = self._run_with_gate(
            {"ok": False, "reason": "quality_gate_failed"})
        self.assertEqual(outcome["outcome"], "failed")
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "escalated")
        self.assertIn("not merged", row["note"])


class RecoverAndMergeCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = str(root / "ledger.db")
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.email", "medic@example.invalid")
        self.git("config", "user.name", "Night Medic")
        (self.repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-m", "initial")
        patcher = mock.patch.object(cli, "LOG_PATH", root / "run.jsonl")
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, *args, check=True):
        proc = subprocess.run(["git", *args], cwd=self.repo,
                              text=True, capture_output=True)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_recover_stashes_dirty_tree_and_removes_stale_lock(self):
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 99  # half fix\n",
                                          encoding="utf-8")
        (self.repo / "scratch.txt").write_text("untracked\n", encoding="utf-8")
        (self.repo / ".git" / "index.lock").write_text("", encoding="utf-8")
        args = SimpleNamespace(db=self.db, repo=str(self.repo), base=None,
                               max_attempts=2)
        _recovered, base = cli._recover(args)
        self.assertEqual(base, "main")
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        self.assertEqual(self.git("status", "--porcelain").stdout.strip(), "")
        self.assertFalse((self.repo / ".git" / "index.lock").exists())
        stash = self.git("stash", "list").stdout
        self.assertIn("night-medic-recovery-", stash)

    def test_merge_conflict_aborts_and_leaves_clean_tree(self):
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.git("commit", "-am", "branch change")
        self.git("checkout", "main")
        (self.repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
        self.git("commit", "-am", "main change")
        ok, detail = gatekeeper.merge_to_main(str(self.repo), "fix/T-1")
        self.assertFalse(ok)
        self.assertIn("merge failed", detail)
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(self.git("status", "--porcelain").stdout.strip(), "")


class ChroniclerTests(unittest.TestCase):
    def test_report_shows_cost_and_escalated(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "ledger.db")
            ledger.add_ticket(db, "T-1", "done one")
            ledger.add_ticket(db, "T-2", "stuck one")
            ledger.add_cost(db, "T-1", 0.5)
            ledger.mark_done(db, "T-1")
            ledger.mark_escalated(db, "T-2", "lease expired; escalated")
            out = chronicler.write_report(db, Path(tmp) / "report.md")
            text = out.read_text(encoding="utf-8")
        self.assertIn("¥0.50", text)
        self.assertIn("Escalated: 1", text)
        self.assertIn("T-2", text)
        self.assertNotIn("placeholder", text)


if __name__ == "__main__":
    unittest.main()
