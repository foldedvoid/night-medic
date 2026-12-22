"""Resilience tests: crash recovery, budget breaker, scout paging, gate."""
import contextlib
import hashlib
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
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
        self.assertEqual(ledger.total_actual_cost(self.db), 0.0)
        self.assertEqual(ledger.add_actual_cost(self.db, "T-1", 0.25), 0.25)
        self.assertIsNone(ledger.add_actual_cost(self.db, "missing", 0.25))
        self.assertEqual(ledger.total_actual_cost(self.db), 0.25)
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
        self.assertEqual(claimed["actual_cost_cny"], 0)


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

    def test_remaining_and_affordable_calls(self):
        env = {"NM_BUDGET_CNY": "1.00", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            self.assertAlmostEqual(budget.remaining_cny(self.db), 1.0)
            self.assertEqual(budget.affordable_calls(self.db), 2)
            ledger.add_cost(self.db, "T-1", 0.5)
            self.assertAlmostEqual(budget.remaining_cny(self.db), 0.5)
            self.assertEqual(budget.affordable_calls(self.db), 1)
            ledger.add_cost(self.db, "T-1", 0.75)
            self.assertEqual(budget.remaining_cny(self.db), 0.0)
            self.assertEqual(budget.affordable_calls(self.db), 0)

    def test_reserve_larger_than_cap_raises_value_error(self):
        env = {"NM_BUDGET_CNY": "0.25", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            for func in (budget.can_afford, budget.remaining_cny,
                         budget.affordable_calls):
                with self.assertRaises(ValueError, msg=func.__name__):
                    func(self.db)

    def test_invalid_env_fails_closed(self):
        # Invalid / negative / zero must raise, never silently default.
        for name, func in (("NM_BUDGET_CNY", budget.cap_cny),
                           ("NM_TICKET_RESERVE_CNY", budget.ticket_reserve_cny)):
            for raw in ("lots", "-1", "0", "nan", "inf"):
                with mock.patch.dict(os.environ, {name: raw}):
                    with self.assertRaises(ValueError, msg=f"{name}={raw}"):
                        func()

    def test_reserve_scales_with_ticket_severity(self):
        env = {"NM_BUDGET_CNY": "10.00", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(budget.reserve_for_severity("BLOCKER"), 1.0)
            self.assertEqual(budget.reserve_for_severity("CRITICAL"), 1.0)
            self.assertEqual(budget.reserve_for_severity("MAJOR"), 0.50)
            self.assertEqual(budget.reserve_for_severity("MINOR"), 0.25)
            self.assertEqual(budget.reserve_for_severity("INFO"), 0.25)
            self.assertEqual(budget.reserve_for_severity(""), 0.50)
            self.assertEqual(budget.reserve_for_severity("UNKNOWN"), 0.50)
            self.assertEqual(budget.reserve_for_severity(None), 0.50)

    def test_severity_scaling_can_be_disabled(self):
        env = {"NM_BUDGET_CNY": "10.00", "NM_TICKET_RESERVE_CNY": "0.50",
               "NM_RESERVE_SEVERITY_SCALE": "0"}
        with mock.patch.dict(os.environ, env):
            for severity in ("BLOCKER", "CRITICAL", "MAJOR", "MINOR", "INFO"):
                self.assertEqual(
                    budget.reserve_for_severity(severity), 0.50,
                    msg=severity,
                )

    def test_severity_scaling_can_be_enabled_explicitly(self):
        env = {"NM_BUDGET_CNY": "10.00", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            for raw in ("1", "true", "yes", "on", " TRUE "):
                with mock.patch.dict(os.environ,
                                     {"NM_RESERVE_SEVERITY_SCALE": raw}):
                    self.assertTrue(budget.severity_scale_enabled(), msg=raw)
                    self.assertEqual(
                        budget.reserve_for_severity("BLOCKER"), 1.0, msg=raw,
                    )

    def test_invalid_severity_scale_fails_closed(self):
        env = {"NM_BUDGET_CNY": "10.00", "NM_TICKET_RESERVE_CNY": "0.50",
               "NM_RESERVE_SEVERITY_SCALE": "lots"}
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(ValueError):
                budget.reserve_for_severity("BLOCKER")

    def test_can_afford_uses_next_claimable_ticket_severity(self):
        ledger.add_ticket(self.db, "T-2", "urgent", severity="BLOCKER")
        env = {"NM_BUDGET_CNY": "1.00", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            # Next claimable ticket is BLOCKER: its scaled reserve is ¥1.00.
            self.assertTrue(budget.can_afford(self.db))   # 0 + 1.0 <= 1
            self.assertEqual(budget.affordable_calls(self.db), 1)
            ledger.add_cost(self.db, "T-1", 0.01)
            self.assertFalse(budget.can_afford(self.db))  # 0.01 + 1.0 > 1
            self.assertEqual(budget.affordable_calls(self.db), 0)
            # Explicit severity overrides the next-ticket lookup.
            self.assertTrue(budget.can_afford(self.db, severity="INFO"))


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

    def test_non_http_base_url_is_rejected(self):
        for base_url in ("file:///etc/passwd", "ftp://example.invalid"):
            with mock.patch.object(scout.urllib.request, "urlopen") as open_mock:
                with self.assertRaises(ValueError):
                    scout.fetch_issues(
                        project_key="proj", token="", base_url=base_url)
            open_mock.assert_not_called()

    def test_imported_issue_ids_use_sha256(self):
        ruff_key = "app.py:F401:4".encode("utf-8")
        self.assertEqual(
            scout._ruff_issue_id("app.py", "F401", 4),
            hashlib.sha256(ruff_key).hexdigest()[:12],
        )
        jsonl_key = "app.py:R1:9:m".encode("utf-8")
        self.assertEqual(
            scout._jsonl_issue_id("app.py", "R1", 9, "m"),
            hashlib.sha256(jsonl_key).hexdigest()[:12],
        )

    def test_branch_param_is_passed_to_sonar_issues_api(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            return sonar_page(1, 1, 1)

        with mock.patch.object(scout.urllib.request, "urlopen", fake_urlopen):
            scout.fetch_issues(project_key="proj", token="", branch="feature-x")
            scout.fetch_issues(project_key="proj", token="")
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(requests[0].full_url).query
        )
        self.assertEqual(query["branch"], ["feature-x"])
        default_query = urllib.parse.parse_qs(
            urllib.parse.urlparse(requests[1].full_url).query
        )
        self.assertNotIn("branch", default_query)

    def test_auth_header_sent_with_token(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            return sonar_page(1, 1, 1)

        with mock.patch.object(scout.urllib.request, "urlopen", fake_urlopen):
            issues = scout.fetch_issues(project_key="proj", token="sekret")  # noqa: S106 - test token
        self.assertEqual(len(issues), 1)
        self.assertEqual(requests[0].headers.get("Authorization"), "Bearer sekret")

    def test_fixture_only_without_project_and_not_forced(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SONAR_TOKEN", None)
            issues = scout.fetch_issues()
        self.assertTrue(issues)  # default fixture
        with self.assertRaises(ValueError):
            scout.fetch_issues(token="", force_sonar=True)

    def test_fetch_issues_filters_fixture_by_severity_and_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "issues.json"
            fixture.write_text(json.dumps({"issues": [
                {"id": "B-1", "title": "b", "file": "a.py", "line": 1,
                 "severity": "BLOCKER", "type": "BUG"},
                {"id": "C-1", "title": "c", "file": "a.py", "line": 2,
                 "severity": "CRITICAL", "type": "CODE_SMELL"},
                {"id": "M-1", "title": "m", "file": "a.py", "line": 3,
                 "severity": "MAJOR", "type": "CODE_SMELL"},
                {"id": "V-1", "title": "v", "file": "a.py", "line": 4,
                 "severity": "MINOR", "type": "VULNERABILITY"},
                {"id": "I-1", "title": "i", "file": "a.py", "line": 5,
                 "severity": "INFO", "type": "BUG"},
            ]}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SONAR_TOKEN", None)
                issues = scout.fetch_issues(
                    fixture_path=str(fixture), min_severity="CRITICAL",
                    types="BUG,CODE_SMELL")
        self.assertEqual([issue["id"] for issue in issues], ["B-1", "C-1"])

    def test_matches_filters_handles_missing_and_unknown_severity(self):
        issue = {"severity": "UNKNOWN", "type": "BUG"}
        self.assertTrue(scout._matches_filters(issue, ("BUG",), None))
        self.assertFalse(scout._matches_filters(issue, ("BUG",), 4))
        self.assertTrue(scout._matches_filters(
            {"severity": "INFO", "type": "BUG"}, ("BUG",), 4))
        self.assertFalse(scout._matches_filters(
            {"severity": "INFO", "type": "CODE_SMELL"}, ("BUG",), None))

    def test_fixture_rejects_malformed_json_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "issues.json"
            fixture.write_text("{\"issues\": [", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                scout.fetch_issues(fixture_path=str(fixture))
            message = str(ctx.exception)
            self.assertIn("malformed fixture JSON", message)
            self.assertIn(str(fixture), message)

    def test_fixture_rejects_non_list_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "issues.json"
            fixture.write_text(json.dumps({"issues": {"id": "X"}}),
                               encoding="utf-8")
            with self.assertRaises(ValueError):
                scout.fetch_issues(fixture_path=str(fixture))
            fixture.write_text(json.dumps({"other": []}), encoding="utf-8")
            with self.assertRaises(ValueError):
                scout.fetch_issues(fixture_path=str(fixture))

    def test_fixture_rejects_issue_missing_id_or_title_naming_index(self):
        cases = [
            ([{"title": "no id"}], "0"),
            ([{"id": "A-1", "title": "ok"}, {"id": "A-2"}], "1"),
            ([{"id": "A-1", "title": "ok"}, "not an object"], "1"),
        ]
        for issues, index in cases:
            with self.subTest(issues=issues), tempfile.TemporaryDirectory() as tmp:
                fixture = Path(tmp) / "issues.json"
                fixture.write_text(json.dumps({"issues": issues}),
                                   encoding="utf-8")
                with self.assertRaises(ValueError) as ctx:
                    scout.fetch_issues(fixture_path=str(fixture))
                self.assertIn(index, str(ctx.exception))

    def test_fetch_issues_sonar_filters_by_severity_rank_and_type(self):
        requests = []
        payload = {
            "paging": {"pageIndex": 1, "pageSize": 100, "total": 5},
            "issues": [
                {"key": "B-1", "rule": "r", "component": "proj:a.py",
                 "severity": "BLOCKER", "type": "BUG"},
                {"key": "C-1", "rule": "r", "component": "proj:a.py",
                 "severity": "CRITICAL", "type": "VULNERABILITY"},
                {"key": "M-1", "rule": "r", "component": "proj:a.py",
                 "severity": "MAJOR", "type": "BUG"},
                {"key": "N-1", "rule": "r", "component": "proj:a.py",
                 "severity": "MINOR", "type": "BUG"},
                {"key": "S-1", "rule": "r", "component": "proj:a.py",
                 "severity": "MAJOR", "type": "CODE_SMELL"},
            ],
        }

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(scout.urllib.request, "urlopen", fake_urlopen):
            issues = scout.fetch_issues(
                project_key="proj", token="", min_severity="MAJOR",
                types="BUG, VULNERABILITY")
        self.assertEqual([issue["id"] for issue in issues], ["B-1", "C-1", "M-1"])
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(requests[0].full_url).query
        )
        self.assertEqual(query["types"], ["BUG,VULNERABILITY"])

    def test_fetch_issues_unknown_min_severity_raises_value_error(self):
        with self.assertRaises(ValueError):
            scout.fetch_issues(token="", fixture_path="unused",
                               min_severity="SEVERE")

    def test_ruff_file_maps_fields_and_stable_ids(self):
        payload = [
            {"code": "F401", "filename": "app.py",
             "location": {"row": 3, "column": 8},
             "message": "`os` imported but unused"},
            {"code": "E501", "filename": "app.py",
             "location": {"row": 7, "column": 1},
             "message": "Line too long\nsecond line"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ruff.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            issues = scout.fetch_issues(ruff_path=str(path), token="")
            again = scout.fetch_issues(ruff_path=str(path), token="")
        self.assertEqual(len(issues), 2)
        first = issues[0]
        self.assertEqual(first["rule"], "F401")
        self.assertEqual(first["file"], "app.py")
        self.assertEqual(first["line"], 3)
        self.assertEqual(first["message"], "`os` imported but unused")
        self.assertEqual(first["title"], "`os` imported but unused")
        self.assertEqual(issues[1]["title"], "Line too long")
        self.assertEqual([issue["id"] for issue in issues],
                         [issue["id"] for issue in again])
        self.assertNotEqual(issues[0]["id"], issues[1]["id"])

    def test_ruff_file_used_instead_of_default_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ruff.json"
            path.write_text(json.dumps([
                {"code": "F401", "filename": "a.py",
                 "location": {"row": 1}, "message": "unused"},
            ]), encoding="utf-8")
            issues = scout.fetch_issues(ruff_path=str(path), token="")
        self.assertEqual([issue["rule"] for issue in issues], ["F401"])

    def test_ruff_file_non_list_payload_raises_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ruff.json"
            path.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                scout.fetch_issues(ruff_path=str(path), token="")

    def test_jsonl_file_maps_fields_and_reports_malformed_lines(self):
        lines = [
            json.dumps({"id": "J-1", "title": "t1", "file": "a.py",
                        "line": 3, "message": "m1", "rule": "R1",
                        "severity": "MAJOR"}),
            "",
            "   ",
            "{not json",
            json.dumps(["not", "an", "object"]),
            json.dumps({"id": "J-2", "file": "b.py", "line": 7,
                        "message": "m2\nsecond line", "rule": "R2"}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "issues.jsonl"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                issues = scout.fetch_issues(jsonl_path=str(path), token="")
        self.assertEqual([issue["id"] for issue in issues], ["J-1", "J-2"])
        first, second = issues
        self.assertEqual(first["title"], "t1")
        self.assertEqual(first["file"], "a.py")
        self.assertEqual(first["line"], 3)
        self.assertEqual(first["message"], "m1")
        self.assertEqual(first["rule"], "R1")
        self.assertEqual(first["severity"], "MAJOR")
        self.assertEqual(second["title"], "m2")
        self.assertEqual(second["severity"], "")
        reported = err.getvalue()
        self.assertIn("line 4", reported)
        self.assertIn("line 5", reported)

    def test_jsonl_file_used_instead_of_default_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "issues.jsonl"
            path.write_text(
                json.dumps({"id": "J-1", "file": "a.py", "line": 1,
                            "message": "m", "rule": "R1"}) + "\n",
                encoding="utf-8",
            )
            issues = scout.fetch_issues(jsonl_path=str(path), token="")
        self.assertEqual([issue["id"] for issue in issues], ["J-1"])


    def test_first_page_429_then_success_uses_retry_after(self):
        sleeps = []
        requests = []
        responses = [
            urllib.error.HTTPError(
                scout.SONAR_BASE_URL, 429, "Too Many Requests",
                {"Retry-After": "2"}, None),
            sonar_page(1, 1, 1),
        ]

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            response = responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

        with mock.patch.object(scout.urllib.request, "urlopen", fake_urlopen):
            issues = scout.fetch_issues(
                project_key="proj", token="", sleep=sleeps.append)
        self.assertEqual(len(issues), 1)
        self.assertEqual(len(requests), 2)
        self.assertEqual(sleeps, [2.0])
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(requests[1].full_url).query
        )
        self.assertEqual(query["p"], ["1"])

    def test_persistent_500_raises_after_retries(self):
        sleeps = []
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            raise urllib.error.HTTPError(
                request.full_url, 500, "Internal Server Error", {}, None)

        with mock.patch.object(scout.urllib.request, "urlopen", fake_urlopen):
            with self.assertRaises(urllib.error.HTTPError):
                scout.fetch_issues(
                    project_key="proj", token="", sleep=sleeps.append)
        self.assertEqual(len(requests), scout.DEFAULT_ATTEMPTS)
        self.assertEqual(len(sleeps), scout.DEFAULT_ATTEMPTS - 1)
        self.assertTrue(all(delay > 0 for delay in sleeps))

    def test_retry_after_is_capped(self):
        sleeps = []

        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests",
                {"Retry-After": "9999"}, None)

        with mock.patch.object(scout.urllib.request, "urlopen", fake_urlopen):
            with self.assertRaises(urllib.error.HTTPError):
                scout.fetch_issues(
                    project_key="proj", token="", attempts=2,
                    sleep=sleeps.append)
        self.assertEqual(sleeps, [scout.MAX_RETRY_DELAY])

    def test_non_transient_error_is_not_retried(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            raise urllib.error.HTTPError(
                request.full_url, 400, "Bad Request", {}, None)

        with mock.patch.object(scout.urllib.request, "urlopen", fake_urlopen):
            with self.assertRaises(urllib.error.HTTPError):
                scout.fetch_issues(
                    project_key="proj", token="", sleep=lambda _delay: None)
        self.assertEqual(len(requests), 1)

    def test_transient_error_accepts_urlerror_and_rejects_others(self):
        self.assertTrue(
            scout._transient_error(urllib.error.URLError("connection refused")))
        self.assertFalse(scout._transient_error(ValueError("unexpected")))

    def test_retry_delay_falls_back_when_retry_after_is_not_a_number(self):
        exc = urllib.error.HTTPError(
            scout.SONAR_BASE_URL, 429, "Too Many Requests",
            {"Retry-After": "soon"}, None)
        delay = scout._retry_delay(exc, attempt=2)
        self.assertAlmostEqual(delay, scout.RETRY_BASE_DELAY * 2)


class GatekeeperTests(unittest.TestCase):
    def test_no_token_tokenless_gate_and_no_gate_opt_in(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            payload = {"projectStatus": {"status": "ERROR"}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        env = {}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("SONAR_TOKEN", None)
            os.environ.pop("NM_ALLOW_NO_GATE", None)
            os.environ.pop("SONAR_PROJECT_KEY", None)
            with mock.patch.object(gatekeeper.urllib.request, "urlopen", fake_urlopen):
                self.assertFalse(gatekeeper.quality_gate_ok(
                    project_key="proj", timeout=0))
            self.assertEqual(len(requests), 1)
            self.assertNotIn("Authorization", requests[0].headers)
            os.environ["NM_ALLOW_NO_GATE"] = "1"
            with mock.patch.object(gatekeeper.urllib.request, "urlopen",
                                   side_effect=AssertionError("gate bypassed")):
                self.assertTrue(gatekeeper.quality_gate_ok(project_key="proj"))
            os.environ.pop("NM_ALLOW_NO_GATE", None)
            self.assertFalse(gatekeeper.quality_gate_ok(project_key=""))

    def test_quality_gate_status_branch_param_and_default_unchanged(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            payload = {"projectStatus": {"status": "OK"}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(gatekeeper.urllib.request, "urlopen", fake_urlopen):
            status = gatekeeper.quality_gate_status(
                "proj", token="", branch="develop")
            self.assertEqual(status, "OK")
            gatekeeper.quality_gate_status("proj", token="")
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(requests[0].full_url).query
        )
        self.assertEqual(query["branch"], ["develop"])
        default_query = urllib.parse.parse_qs(
            urllib.parse.urlparse(requests[1].full_url).query
        )
        self.assertNotIn("branch", default_query)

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
                project_key="proj", token="sekret",  # noqa: S106 - test token
                timeout=30, interval=15,
                sleep=fake_sleep, now=fake_now,
            )
        self.assertFalse(ok)
        self.assertGreaterEqual(clock["now"], 30)

    def test_poll_backs_off_exponentially_capped_at_60s(self):
        clock = {"now": 0.0}
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        with mock.patch.object(
            gatekeeper, "quality_gate_status",
            side_effect=["NONE"] * 5 + ["OK"],
        ):
            ok = gatekeeper.quality_gate_ok(
                project_key="proj", token="sekret",  # noqa: S106 - test token
                timeout=1000, interval=15,
                sleep=fake_sleep, now=lambda: clock["now"], random=lambda: 0.0,
            )
        self.assertTrue(ok)
        self.assertEqual(sleeps, [15.0, 30.0, 60.0, 60.0, 60.0])

    def test_poll_adds_small_injectable_jitter(self):
        clock = {"now": 0.0}
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        with mock.patch.object(
            gatekeeper, "quality_gate_status", side_effect=["NONE", "OK"],
        ):
            ok = gatekeeper.quality_gate_ok(
                project_key="proj", token="sekret",  # noqa: S106 - test token
                timeout=1000, interval=15,
                sleep=fake_sleep, now=lambda: clock["now"], random=lambda: 0.5,
            )
        self.assertTrue(ok)
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 15.5)

    def test_poll_sleep_never_exceeds_overall_timeout(self):
        clock = {"now": 0.0}
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        with mock.patch.object(
            gatekeeper, "quality_gate_status", return_value="NONE",
        ):
            ok = gatekeeper.quality_gate_ok(
                project_key="proj", token="sekret",  # noqa: S106 - test token
                timeout=20, interval=15,
                sleep=fake_sleep, now=lambda: clock["now"], random=lambda: 0.0,
            )
        self.assertFalse(ok)
        self.assertEqual(sleeps, [15.0, 5.0])
        self.assertEqual(clock["now"], 20.0)


class FixerResilienceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        log_patcher = mock.patch.dict(
            os.environ, {"NM_LOG_PATH": str(root / "logs" / "run.jsonl")}
        )
        log_patcher.start()
        self.addCleanup(log_patcher.stop)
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
        proc = subprocess.run(  # noqa: S603, S607 - fixed argv list, no shell; git from PATH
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
        self.assertEqual(row["cost_cny"], 0.50)  # reserve pinned by env above

    def test_new_fix_branch_is_created_from_base_not_foreign_branch(self):
        # Starting on a foreign branch must not make the new fix branch
        # inherit its history; it is created explicitly from the base branch.
        self.git("checkout", "-b", "foreign")
        (self.repo / "foreign.txt").write_text("foreign\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-m", "foreign change")
        main_sha = self.git("rev-parse", "main").stdout.strip()
        foreign_sha = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(main_sha, foreign_sha)
        env = {"NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            result = fixer.fix_next(self.db, repo_dir=self.repo,
                                    tirion_cmd=self.tirion_cmd)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["branch"], "fix/T-1")
        self.assertEqual(self.git("rev-parse", "fix/T-1^").stdout.strip(),
                         main_sha)

    def test_severity_scales_pre_deducted_reserve(self):
        ledger.add_ticket(self.db, "T-2", "urgent", file="app.py", line=1,
                          severity="BLOCKER")
        env = {"NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            result = fixer.fix_next(self.db, repo_dir=self.repo,
                                    tirion_cmd=self.tirion_cmd)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["ticket"], "T-2")
        row = [t for t in ledger.list_tickets(self.db) if t["id"] == "T-2"][0]
        self.assertEqual(row["cost_cny"], 1.00)  # BLOCKER: flat ¥0.50 x2

    def test_severity_scaled_reserve_blocks_budget_exhausted(self):
        ledger.add_ticket(self.db, "T-2", "urgent", file="app.py", line=1,
                          severity="BLOCKER")
        ledger.add_cost(self.db, "T-1", 0.01)
        env = {"NM_BUDGET_CNY": "1.00", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            result = fixer.fix_next(self.db, repo_dir=self.repo,
                                    tirion_cmd=self.tirion_cmd)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "budget_exhausted")
        row = [t for t in ledger.list_tickets(self.db) if t["id"] == "T-2"][0]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["attempts"], 0)

    def test_budget_exhausted_releases_ticket_to_open(self):
        # Reserve must not exceed the cap (that misconfiguration raises), so
        # exhaust the cap by recorded spend instead.
        ledger.add_cost(self.db, "T-1", 0.60)
        env = {"NM_BUDGET_CNY": "1.00", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            result = fixer.fix_next(self.db, repo_dir=self.repo,
                                    tirion_cmd=self.tirion_cmd)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "budget_exhausted")
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["cost_cny"], 0.60)


    def test_agent_failure_stashes_edits_and_returns_to_clean_base(self):
        failing = self.repo.parent / "failing_agent.py"
        failing.write_text(
            "import sys\n"
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# failed edit\\n')\n"
            "with open('untracked.txt', 'w', encoding='utf-8') as fh:\n"
            "    fh.write('scratch\\n')\n"
            "sys.exit(3)\n",
            encoding="utf-8",
        )
        events = []
        env = {"NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            result = fixer.fix_next(
                self.db, repo_dir=self.repo,
                tirion_cmd=f"{sys.executable} {failing}",
                log=lambda event, **fields: events.append(event),
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "agent_failed")
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "main",
        )
        self.assertEqual(self.git("status", "--porcelain").stdout.strip(), "")
        self.assertIn("night-medic-failed-T-1-",
                      self.git("stash", "list").stdout)
        self.assertIn("fixer.stashed", events)

    def test_agent_output_persisted_to_log_and_event(self):
        chatty = self.repo.parent / "chatty_agent.py"
        chatty.write_text(
            "import sys\n"
            "print('KNOWN-STDOUT-' + 'x' * 3000)\n"
            "print('KNOWN-STDERR-tail', file=sys.stderr)\n"
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n",
            encoding="utf-8",
        )
        events = []
        log_file = self.repo.parent / "custom-logs" / "run.jsonl"
        env = {"NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50",
               "NM_LOG_PATH": str(log_file)}
        with mock.patch.dict(os.environ, env):
            result = fixer.fix_next(
                self.db, repo_dir=self.repo,
                tirion_cmd=f"{sys.executable} {chatty}",
                log=lambda event, **fields: events.append((event, fields)),
            )
        self.assertTrue(result["ok"], result)
        agent_log = log_file.parent / "agent-T-1.log"
        self.assertTrue(agent_log.is_file())
        text = agent_log.read_text(encoding="utf-8")
        self.assertIn("KNOWN-STDOUT-", text)
        self.assertIn("x" * 3000, text)  # full output, not just a 2000-char tail
        self.assertIn("KNOWN-STDERR-tail", text)
        logged = [fields for event, fields in events if event == "fixer.agent_log"]
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0]["ticket"], "T-1")
        self.assertEqual(logged[0]["path"], str(agent_log))

    def test_agent_log_caps_size_by_truncating_middle(self):
        noisy = self.repo.parent / "noisy_agent.py"
        noisy.write_text(
            "print('HEAD-MARK-' + 'x' * 5000 + '-TAIL-MARK')\n"
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n",
            encoding="utf-8",
        )
        env = {"NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(fixer, "DEFAULT_AGENT_LOG_MAX_BYTES", 400):
            result = fixer.fix_next(
                self.db, repo_dir=self.repo,
                tirion_cmd=f"{sys.executable} {noisy}",
            )
        self.assertTrue(result["ok"], result)
        agent_log = Path(os.environ["NM_LOG_PATH"]).parent / "agent-T-1.log"
        raw = agent_log.read_bytes()
        self.assertLessEqual(len(raw), 400)
        text = raw.decode("utf-8")
        self.assertIn("HEAD-MARK-", text)
        self.assertIn("-TAIL-MARK", text)
        self.assertIn("[truncated]", text)
        self.assertLess(text.count("x"), 4000)

    def test_agent_log_path_defaults_to_logs_dir(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NM_LOG_PATH", None)
            self.assertEqual(fixer._agent_log_path("T-7"),
                             Path("logs") / "agent-T-7.log")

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
        # Pre-claim dirty guard fires before checkout is even attempted;
        # either way the ticket is neither charged nor burned.
        self.assertEqual(result["reason"], "dirty_tree")
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["cost_cny"], 0)



class EndToEndFixAndMergeTests(unittest.TestCase):
    """Full fixer+gatekeeper cycle in a temp git repo: fix committed, merged, done."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        log_patcher = mock.patch.dict(
            os.environ, {"NM_LOG_PATH": str(root / "logs" / "run.jsonl")}
        )
        log_patcher.start()
        self.addCleanup(log_patcher.stop)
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
        self.agent = root / "fake_agent.py"
        self.agent.write_text(
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n",
            encoding="utf-8",
        )
        ledger.add_ticket(self.db, "T-1", "smell", file="app.py", line=1)
        patcher = mock.patch.object(cli, "LOG_PATH", root / "run.jsonl")
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, *args):
        proc = subprocess.run(  # noqa: S603, S607 - fixed argv list, no shell; git from PATH
            ["git", *args], cwd=self.repo, text=True, capture_output=True
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_fixer_commit_then_gatekeeper_merge_marks_ticket_done(self):
        args = SimpleNamespace(
            db=self.db, repo=str(self.repo),
            tirion_cmd=f"{sys.executable} {self.agent}",
            project="", base=None, gate_timeout=1, gate_interval=0.1,
        )
        env = {"NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50",
               "NM_ALLOW_NO_GATE": "1"}
        with mock.patch.dict(os.environ, env, clear=False):
            for key in ("SONAR_TOKEN", "SONAR_PROJECT_KEY",
                        "NM_SKIP_GATE_TESTS"):
                os.environ.pop(key, None)
            outcome = cli._run_one(args)
        self.assertEqual(outcome["outcome"], "merged", outcome)
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "done")
        self.assertIsNone(row["lease_until"])
        # The fix landed on main and the fix branch was cleaned up.
        self.assertIn("# fixed", (self.repo / "app.py").read_text(encoding="utf-8"))
        main_text = self.git("show", "main:app.py").stdout
        self.assertIn("# fixed", main_text)
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "main",
        )
        branches = self.git("branch", "--list", "fix/T-1").stdout.strip()
        self.assertEqual(branches, "")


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
        proc = subprocess.run(["git", *args],  # noqa: S603, S607 - fixed argv list, no shell; git from PATH
                              cwd=self.repo,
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
        self.assertIn("conflicted files: app.py", detail)
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(self.git("status", "--porcelain").stdout.strip(), "")

    def test_gate_and_merge_conflict_logs_conflicted_file(self):
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.git("commit", "-am", "branch change")
        self.git("checkout", "main")
        (self.repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
        self.git("commit", "-am", "main change")
        events = []
        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "quality_gate_ok", return_value=True):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1",
                log=lambda event, **fields: events.append((event, fields)))
        self.assertEqual(result["reason"], "merge_failed")
        self.assertIn("conflicted files: app.py", result["detail"])
        failed = [fields for event, fields in events
                  if event == "gate.merge_failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("conflicted files: app.py", failed[0]["detail"])
        self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())


class WatchdogLogRotationTests(unittest.TestCase):
    def test_watchdog_log_over_one_megabyte_is_rotated_at_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            script = root / "scripts" / "night_watchdog.sh"
            script.write_text(
                (Path(__file__).resolve().parents[1] / "scripts" /
                 "night_watchdog.sh").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            logs = root / "logs"
            logs.mkdir()
            (logs / "night-shift-state.json").write_text(
                json.dumps({"deadline": "2020-01-01T00:00:00Z"}),
                encoding="utf-8",
            )
            big = b"x" * (1024 * 1024 + 1)
            (logs / "night-watchdog.log").write_bytes(big)
            proc = subprocess.run(  # noqa: S603, S607 - fixed argv list, no shell; bash from PATH
                ["bash", str(script)], cwd=root, text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((logs / "night-watchdog.log.1").exists())
            self.assertEqual(
                (logs / "night-watchdog.log.1").read_bytes(), big
            )
            self.assertLess((logs / "night-watchdog.log").stat().st_size, 1024)

    def test_logs_at_five_megabytes_are_rotated_to_dot_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            script = root / "scripts" / "night_watchdog.sh"
            script.write_text(
                (Path(__file__).resolve().parents[1] / "scripts" /
                 "night_watchdog.sh").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            logs = root / "logs"
            logs.mkdir()
            (logs / "night-shift-state.json").write_text(
                json.dumps({"deadline": "2020-01-01T00:00:00Z"}),
                encoding="utf-8",
            )
            big = b"x" * (5 * 1024 * 1024 + 1)
            (logs / "night-watchdog.log").write_bytes(big)
            (logs / "night-shift-stdout.log").write_bytes(big)
            proc = subprocess.run(  # noqa: S603, S607 - fixed argv list, no shell; bash from PATH
                ["bash", str(script)], cwd=root, text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((logs / "night-watchdog.log.1").exists())
            self.assertGreaterEqual(
                (logs / "night-watchdog.log.1").stat().st_size, len(big)
            )
            self.assertTrue((logs / "night-shift-stdout.log.1").exists())
            self.assertEqual(
                (logs / "night-shift-stdout.log.1").read_bytes(), big
            )
            self.assertLess((logs / "night-watchdog.log").stat().st_size, 1024)
            self.assertFalse((logs / "night-shift-stdout.log").exists())


class WatchdogRestartTests(unittest.TestCase):
    def test_killed_sleeper_is_restarted_once(self):
        root_script = (Path(__file__).resolve().parents[1] / "scripts" /
                       "night_watchdog.sh")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "logs").mkdir()
            (root / "scripts" / "night_watchdog.sh").write_text(
                root_script.read_text(encoding="utf-8"), encoding="utf-8")
            shift = root / "scripts" / "night_shift.sh"
            shift.write_text(
                "#!/usr/bin/env bash\n"
                "echo relaunch >> logs/relaunches\n"
                "exec sleep 30\n",
                encoding="utf-8")
            shift.chmod(0o755)
            sleeper = subprocess.Popen(["sleep", "30"])  # noqa: S603, S607 - fixed argv list, no shell; sleep from PATH
            (root / "logs" / "dispatch.pid").write_text(
                str(sleeper.pid), encoding="utf-8")
            env = os.environ.copy()
            env["NM_WATCHDOG_POLL_INTERVAL"] = "0.1"
            watchdog = subprocess.Popen(  # noqa: S603, S607 - fixed argv list, no shell; bash from PATH
                ["bash", str(root / "scripts" / "night_watchdog.sh")],
                cwd=root, env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            new_pid = None
            try:
                time.sleep(0.2)
                sleeper.kill()
                sleeper.wait(timeout=5)
                relaunches = root / "logs" / "relaunches"
                deadline = time.time() + 5
                while time.time() < deadline and not relaunches.exists():
                    time.sleep(0.05)
                self.assertTrue(relaunches.exists(),
                                "watchdog did not relaunch dead sleeper")
                time.sleep(0.4)
                lines = relaunches.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 1,
                                 "watchdog must restart the sleeper once")
                new_pid = int((root / "logs" / "dispatch.pid").read_text(
                    encoding="utf-8").strip())
                self.assertNotEqual(new_pid, sleeper.pid)
                os.kill(new_pid, 0)
            finally:
                watchdog.kill()
                watchdog.wait(timeout=5)
                if new_pid is not None:
                    try:
                        os.kill(new_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if sleeper.poll() is None:
                    sleeper.kill()
                    sleeper.wait(timeout=5)


class Kill9DrillWatchdogTests(unittest.TestCase):
    def test_drill_prints_pass_after_watchdog_restart_phase(self):
        root = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        env["NM_DRILL_WATCHDOG"] = "1"
        proc = subprocess.run(  # noqa: S603, S607 - fixed argv list, no shell; bash from PATH
            ["bash", str(root / "scripts" / "kill9_drill.sh")],
            cwd=root, text=True, capture_output=True, env=env,
            timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("DRILL PASS", proc.stdout)
        self.assertIn("watchdog restarted sleeper once", proc.stdout)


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
        self.assertIn("Totals: attempts 0, cost ¥0.50", text)
        self.assertNotIn("placeholder", text)


class NightShiftPreflightTests(unittest.TestCase):
    SCRIPT = (Path(__file__).resolve().parents[1] / "scripts" /
              "night_shift.sh")

    def _repo(self, tmp):
        root = Path(tmp) / "night-medic"
        (root / "scripts").mkdir(parents=True)
        (root / "logs").mkdir()
        (root / "omega-agent").mkdir()
        (root / "night_medic").mkdir()
        (root / "night_medic" / "ok.py").write_text(
            "VALUE = 1\n", encoding="utf-8")
        (root / "scripts" / "night_shift.sh").write_text(
            self.SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
        return root

    def _run(self, root):
        env = os.environ.copy()
        env["NM_HOME"] = str(root / "nm-home")
        return subprocess.run(  # noqa: S603, S607 - fixed argv list, no shell; bash from PATH
            ["bash", str(root / "scripts" / "night_shift.sh")],
            cwd=root, text=True, capture_output=True, env=env)

    def _write_launcher(self, tmp):
        (Path(tmp) / "with-deepseek.py").write_text(
            "print('deepseek-ran')\n", encoding="utf-8")

    def test_missing_with_deepseek_fails_with_clear_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            proc = self._run(root)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("missing with-deepseek.py", proc.stderr)
            self.assertFalse((root / "logs" / "dispatch.lock").exists())

    def test_preflight_compiles_and_execs_with_deepseek(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            self._write_launcher(tmp)
            proc = self._run(root)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("deepseek-ran", proc.stdout)

    def test_python_compile_failure_aborts_before_exec(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            self._write_launcher(tmp)
            (root / "night_medic" / "bad.py").write_text(
                "def broken(:\n", encoding="utf-8")
            proc = self._run(root)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("compileall failed", proc.stderr)
            self.assertNotIn("deepseek-ran", proc.stdout)

    def test_typecheck_runs_only_when_node_modules_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._repo(tmp)
            self._write_launcher(tmp)
            proc = self._run(root)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("deepseek-ran", proc.stdout)
            bin_dir = root / "omega-agent" / "node_modules" / ".bin"
            bin_dir.mkdir(parents=True)
            tsc = bin_dir / "tsc"
            tsc.write_text(
                "#!/usr/bin/env bash\necho typecheck-fake >&2\nexit 1\n",
                encoding="utf-8")
            tsc.chmod(0o755)
            proc = self._run(root)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("omega-agent typecheck failed", proc.stderr)
            self.assertNotIn("deepseek-ran", proc.stdout)


if __name__ == "__main__":
    unittest.main()
