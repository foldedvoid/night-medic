"""CLI surface and error-path tests.

The resilience suite covers the happy paths of the ledger/gate/fixer core;
this file covers what an operator actually runs (scout/status/report/
run-one/run-loop/recover, argument parsing, exit codes) plus the failure
branches that must fail closed: gate ERROR/timeout, merge checkout/abort
failures, agent error/failure, no-change and commit-failure fixes, and
ledger rollback on error.
"""
import contextlib
import io
import json
import os
import runpy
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

from night_medic import chronicler, cli, fixer, gatekeeper, ledger
from sample_target.calc import add_item, safe_divide, total

ENV_KEYS = (
    "SONAR_TOKEN", "SONAR_PROJECT_KEY", "NM_ALLOW_NO_GATE",
    "NM_BUDGET_CNY", "NM_TICKET_RESERVE_CNY", "TIRION_CMD",
)


def clean_env(test):
    patcher = mock.patch.dict(os.environ, {}, clear=False)
    patcher.start()
    test.addCleanup(patcher.stop)
    for key in ENV_KEYS:
        os.environ.pop(key, None)


def capture(func, *args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        result = func(*args, **kwargs)
    return result, out.getvalue(), err.getvalue()


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class TempDbCase(unittest.TestCase):
    def setUp(self):
        clean_env(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = str(self.root / "ledger.db")
        patcher = mock.patch.object(cli, "LOG_PATH", self.root / "logs" / "run.jsonl")
        patcher.start()
        self.addCleanup(patcher.stop)

    def log_entries(self):
        path = self.root / "logs" / "run.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class GitRepoCase(TempDbCase):
    """Temp git repo on main with one committed app + passing test."""

    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.email", "medic@example.invalid")
        self.git("config", "user.name", "Night Medic")
        (self.repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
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

    def git(self, *args, check=True):
        proc = subprocess.run(["git", *args], cwd=self.repo,
                              text=True, capture_output=True)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def write_agent(self, body, name="agent.py"):
        agent = self.root / name
        agent.write_text(body, encoding="utf-8")
        return f"{sys.executable} {agent}"


class CliScoutStatusReportTests(TempDbCase):
    def scout_args(self, **overrides):
        args = SimpleNamespace(db=self.db, repo=str(self.root), project="",
                               fixture=None, sonar=False)
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def test_scout_fixture_adds_then_is_idempotent(self):
        fixture = self.root / "issues.json"
        fixture.write_text(json.dumps({"issues": [
            {"id": "NM-1", "title": "smell", "file": "app.py", "line": 4,
             "message": "fix it", "rule": "python:S1"},
            {"id": "NM-2", "title": "bug", "file": "app.py", "line": 9},
        ]}), encoding="utf-8")
        rc, out, _ = capture(cli.cmd_scout, self.scout_args(fixture=str(fixture)))
        self.assertEqual(rc, 0)
        self.assertIn("scouted 2 issue(s) from fixture, added 2", out)
        rc, out, _ = capture(cli.cmd_scout, self.scout_args(fixture=str(fixture)))
        self.assertEqual(rc, 0)
        self.assertIn("added 0 new ticket(s)", out)  # re-scout never duplicates
        self.assertEqual(len(ledger.list_tickets(self.db)), 2)
        events = [e for e in self.log_entries() if e["event"] == "scout.done"]
        self.assertEqual([e["added"] for e in events], [2, 0])

    def test_scout_project_source_label_and_sonar_flag(self):
        issue = {"id": "S-1", "title": "t", "file": "a.py", "line": 1,
                 "message": "m", "rule": "r"}
        with mock.patch.object(cli.scout, "fetch_issues", return_value=[issue]) as fetch:
            rc, out, _ = capture(
                cli.cmd_scout, self.scout_args(project="proj", sonar=True))
        self.assertEqual(rc, 0)
        self.assertIn("from sonar", out)
        fetch.assert_called_once_with(
            project_key="proj", fixture_path=None, force_sonar=True)

    def test_scout_value_error_is_exit_2_not_traceback(self):
        with mock.patch.object(
                cli.scout, "fetch_issues",
                side_effect=ValueError("project_key is required")):
            rc, _out, err = capture(cli.cmd_scout, self.scout_args(sonar=True))
        self.assertEqual(rc, 2)
        self.assertIn("scout: project_key is required", err)
        self.assertEqual(ledger.list_tickets(self.db), [])

    def test_status_counts_unknown_status_and_cost(self):
        ledger.add_ticket(self.db, "T-1", "open one")
        ledger.add_ticket(self.db, "T-2", "done one")
        ledger.mark_done(self.db, "T-2")
        ledger.add_ticket(self.db, "T-3", "odd one")
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tickets SET status = 'weird' WHERE id = 'T-3'")
        ledger.add_cost(self.db, "T-2", 1.25)
        rc, out, _ = capture(cli.cmd_status, SimpleNamespace(db=self.db, repo="."))
        self.assertEqual(rc, 0)
        for line in ("open: 1", "claimed: 0", "done: 1", "failed: 0",
                     "escalated: 0", "weird: 1"):
            self.assertIn(line, out)
        self.assertIn("cost: ¥1.25 / ¥28.00", out)

    def test_report_command_writes_file_and_logs(self):
        ledger.add_ticket(self.db, "T-1", "smell")
        out_path = self.root / "reports" / "morning.md"
        rc, out, _ = capture(cli.cmd_report,
                             SimpleNamespace(db=self.db, repo=".", out=str(out_path)))
        self.assertEqual(rc, 0)
        self.assertIn("report written to", out)
        self.assertIn("Outstanding: 1", out_path.read_text(encoding="utf-8"))
        self.assertEqual(self.log_entries()[-1]["event"], "report.written")

    def test_log_event_appends_sorted_jsonl(self):
        entry = cli.log_event("test.event", ticket="T-1", count=2)
        self.assertEqual(entry["event"], "test.event")
        self.assertIn("ts", entry)
        lines = (self.root / "logs" / "run.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0])["ticket"], "T-1")


class CliRunOneTests(TempDbCase):
    def setUp(self):
        super().setUp()
        ledger.add_ticket(self.db, "T-1", "smell")
        self.args = SimpleNamespace(
            db=self.db, repo=str(self.root), tirion_cmd=None, project="",
            base=None, gate_timeout=1, gate_interval=0.1)

    def run_cmd(self, fix_result, gate_result=None):
        with mock.patch.object(cli.fixer, "fix_next", return_value=fix_result), \
                mock.patch.object(cli.gatekeeper, "gate_and_merge",
                                  return_value=gate_result):
            return capture(cli.cmd_run_one, self.args)

    def test_idle_queue_is_exit_0(self):
        rc, out, _ = self.run_cmd(None)
        self.assertEqual(rc, 0)
        self.assertIn("no claimable tickets", out)
        self.assertEqual(self.log_entries()[-1]["event"], "run_one.idle")

    def test_merged_is_exit_0(self):
        ledger.claim_next(self.db, branch="fix/T-1")
        rc, out, _ = self.run_cmd(
            {"ticket": "T-1", "ok": True, "branch": "fix/T-1"},
            {"ok": True, "reason": "merged"})
        self.assertEqual(rc, 0)
        self.assertIn("fixed and merged from fix/T-1", out)

    def test_gate_rejection_is_exit_1_and_escalates(self):
        ledger.claim_next(self.db, branch="fix/T-1")
        rc, out, _ = self.run_cmd(
            {"ticket": "T-1", "ok": True, "branch": "fix/T-1"},
            {"ok": False, "reason": "quality_gate_failed"})
        self.assertEqual(rc, 1)
        self.assertIn("but not merged: quality_gate_failed", out)
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "escalated")

    def test_fix_failure_and_budget_outcomes(self):
        rc, out, _ = self.run_cmd(
            {"ticket": "T-1", "ok": False, "branch": "fix/T-1",
             "reason": "agent_failed"})
        self.assertEqual(rc, 1)
        self.assertIn("ticket T-1 failed: agent_failed", out)
        with mock.patch.object(
                cli.fixer, "fix_next",
                return_value={"ticket": "T-1", "ok": False,
                              "branch": "fix/T-1", "reason": "budget_exhausted"}):
            outcome = cli._run_one(self.args)
        self.assertEqual(outcome["outcome"], "budget_exhausted")


class CliRunLoopTests(TempDbCase):
    def loop_args(self, **overrides):
        args = SimpleNamespace(
            db=self.db, repo=str(self.root), tirion_cmd=None, project="",
            base=None, gate_timeout=1, gate_interval=0.1,
            max_tickets=50, max_hours=7.0, max_attempts=2,
            out=str(self.root / "report.md"))
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def run_loop(self, outcomes, recovered=(), **overrides):
        with mock.patch.object(cli, "_recover",
                               return_value=(list(recovered), "main")), \
                mock.patch.object(cli, "_run_one", side_effect=outcomes):
            return capture(cli.cmd_run_loop, self.loop_args(**overrides))

    def test_loop_merged_failed_then_idle(self):
        rc, out, _ = self.run_loop([
            {"outcome": "merged", "ticket": "T-1", "branch": "fix/T-1"},
            {"outcome": "failed", "ticket": "T-2", "reason": "agent_failed"},
            {"outcome": "idle"},
        ], recovered=[{"id": "T-0", "status": "open", "attempts": 1}])
        self.assertEqual(rc, 0)
        self.assertIn("recovered 1 expired ticket(s)", out)
        self.assertIn("loop stopped (no_tickets): 2 ticket(s) processed, 1 merged", out)
        self.assertTrue((self.root / "report.md").exists())
        stop = [e for e in self.log_entries() if e["event"] == "loop.stop"][-1]
        self.assertEqual((stop["reason"], stop["processed"], stop["merged"]),
                         ("no_tickets", 2, 1))

    def test_loop_stops_on_budget_and_on_max_tickets(self):
        rc, out, _ = self.run_loop([{"outcome": "budget_exhausted", "ticket": "T-1"}])
        self.assertEqual(rc, 0)
        self.assertIn("loop stopped (budget_exhausted): 0 ticket(s)", out)
        merged = {"outcome": "merged", "ticket": "T-1", "branch": "fix/T-1"}
        rc, out, _ = self.run_loop([merged, merged, merged], max_tickets=2)
        self.assertEqual(rc, 0)
        self.assertIn("loop stopped (max_tickets): 2 ticket(s) processed, 2 merged", out)

    def test_loop_timeout_before_first_ticket(self):
        # A deadline already in the past must stop without claiming work.
        rc, out, _ = self.run_loop([], max_hours=-1.0)
        self.assertEqual(rc, 0)
        self.assertIn("loop stopped (timeout): 0 ticket(s)", out)


class CliRecoverTests(GitRepoCase):
    def recover_args(self, **overrides):
        args = SimpleNamespace(db=self.db, repo=str(self.repo), base=None,
                               max_attempts=2)
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    def test_cmd_recover_reports_expired_ticket(self):
        ledger.add_ticket(self.db, "T-1", "smell")
        ledger.claim_next(self.db, lease_seconds=30)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tickets SET lease_until = ? WHERE id = 'T-1'",
                         (time.time() - 5,))
        rc, out, _ = capture(cli.cmd_recover, self.recover_args())
        self.assertEqual(rc, 0)
        self.assertIn("recovered T-1: -> open (attempts=1)", out)
        self.assertIn("1 ticket(s) recovered; repo on main", out)
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "open")

    def test_recover_checkout_failure_is_reported_not_swallowed(self):
        _recovered, base = capture(
            cli._recover, self.recover_args(base="no-such-branch"))[0]
        self.assertEqual(base, "no-such-branch")
        entry = [e for e in self.log_entries()
                 if e["event"] == "resume.recovered"][-1]
        self.assertFalse(entry["checkout_ok"])

    def test_recover_stash_failure_leaves_tree_dirty_and_logs(self):
        (self.repo / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
        real_git = fixer.git

        def flaky_git(repo_dir, *args):
            if args[:2] == ("stash", "push"):
                return SimpleNamespace(returncode=1, stdout="", stderr="stash boom")
            return real_git(repo_dir, *args)

        with mock.patch.object(cli.fixer, "git", side_effect=flaky_git):
            _result, _out, err = capture(cli._recover, self.recover_args())
        self.assertIn("git stash failed, tree left dirty", err)
        self.assertIn("VALUE = 99",
                      (self.repo / "app.py").read_text(encoding="utf-8"))
        self.assertIn("resume.stash_failed",
                      [e["event"] for e in self.log_entries()])

    def test_recover_lock_remove_failure_is_logged(self):
        (self.repo / ".git" / "index.lock").write_text("", encoding="utf-8")
        with mock.patch.object(Path, "unlink", side_effect=OSError("locked")):
            _result, _out, err = capture(cli._recover, self.recover_args())
        self.assertIn("could not remove stale", err)
        self.assertIn("resume.lock_remove_failed",
                      [e["event"] for e in self.log_entries()])


class ParserAndMainTests(TempDbCase):
    def test_parser_defaults_and_explicit_options(self):
        parser = cli.build_parser()
        args = parser.parse_args(["status"])
        self.assertEqual((args.db, args.repo), ("night_medic.db", "."))
        args = parser.parse_args([
            "run-loop", "--db", "x.db", "--repo", "r", "--max-tickets", "3",
            "--max-hours", "1.5", "--max-attempts", "4", "--out", "o.md",
            "--project", "p", "--base", "develop", "--gate-timeout", "9",
            "--gate-interval", "2", "--tirion-cmd", "agent --fast"])
        self.assertEqual(args.func, cli.cmd_run_loop)
        self.assertEqual((args.max_tickets, args.max_hours, args.max_attempts),
                         (3, 1.5, 4))
        self.assertEqual((args.project, args.base, args.tirion_cmd),
                         ("p", "develop", "agent --fast"))
        args = parser.parse_args(["scout", "--sonar", "--fixture", "f.json"])
        self.assertTrue(args.sonar)
        self.assertEqual(args.fixture, "f.json")
        args = parser.parse_args(["recover", "--base", "main"])
        self.assertEqual(args.func, cli.cmd_recover)
        args = parser.parse_args(["report"])
        self.assertEqual(args.out, "reports/morning-report.md")
        args = parser.parse_args(["run-one"])
        self.assertEqual(args.func, cli.cmd_run_one)

    def test_parser_rejects_unknown_and_missing_command(self):
        parser = cli.build_parser()
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(["bogus"])
            self.assertEqual(ctx.exception.code, 2)
            with self.assertRaises(SystemExit):
                parser.parse_args([])

    def test_main_status_and_invalid_budget_exit_2(self):
        rc, out, _ = capture(cli.main, ["status", "--db", self.db])
        self.assertEqual(rc, 0)
        self.assertIn("open: 0", out)
        with mock.patch.dict(os.environ, {"NM_BUDGET_CNY": "banana"}):
            rc, _out, err = capture(cli.main, ["status", "--db", self.db])
        self.assertEqual(rc, 2)
        self.assertIn("night-medic:", err)
        self.assertIn("NM_BUDGET_CNY", err)

    def test_module_main_guard(self):
        with mock.patch.object(sys, "argv",
                               ["night-medic", "status", "--db", self.db]):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                with self.assertRaises(SystemExit) as ctx:
                    runpy.run_module("night_medic.cli", run_name="__main__")
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("open: 0", out.getvalue())


class GatekeeperEdgeTests(GitRepoCase):
    def test_quality_gate_status_without_token_is_none(self):
        self.assertEqual(gatekeeper.quality_gate_status("proj", token=""), "NONE")
        self.assertFalse(gatekeeper.gate_configured(token=""))
        self.assertTrue(gatekeeper.gate_configured(token="sekret"))

    def test_quality_gate_status_ok_and_unknown_payloads(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            payload = ({"projectStatus": {"status": "OK"}}
                       if len(requests) == 1 else {})
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(gatekeeper.urllib.request, "urlopen", fake_urlopen):
            self.assertEqual(
                gatekeeper.quality_gate_status(
                    "my proj", token="sekret", base_url="https://example.invalid/"),
                "OK")
            self.assertEqual(
                gatekeeper.quality_gate_status("proj", token="sekret"), "UNKNOWN")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(requests[0].full_url).query)
        self.assertEqual(query["projectKey"], ["my proj"])
        self.assertEqual(requests[0].headers.get("Authorization"), "Bearer sekret")

    def test_quality_gate_ok_ok_error_and_missing_project(self):
        with mock.patch.object(gatekeeper, "quality_gate_status", return_value="OK"):
            self.assertTrue(gatekeeper.quality_gate_ok(
                project_key="proj", token="sekret"))
        with mock.patch.object(gatekeeper, "quality_gate_status", return_value="ERROR"):
            self.assertFalse(gatekeeper.quality_gate_ok(
                project_key="proj", token="sekret"))
        with self.assertRaises(ValueError):
            gatekeeper.quality_gate_ok(project_key="", token="sekret")
        with mock.patch.dict(os.environ, {"SONAR_PROJECT_KEY": "env-proj"}), \
                mock.patch.object(gatekeeper, "quality_gate_status",
                                  return_value="OK") as status:
            self.assertTrue(gatekeeper.quality_gate_ok(token="sekret"))
        status.assert_called_once_with("env-proj", token="sekret",
                                       base_url=gatekeeper.DEFAULT_BASE_URL)

    def test_default_base_branch_falls_back_to_current_then_main(self):
        self.git("branch", "-m", "main", "trunk")
        self.assertEqual(gatekeeper.default_base_branch(str(self.repo)), "trunk")
        self.git("checkout", "--detach", "HEAD")
        self.assertEqual(gatekeeper.default_base_branch(str(self.repo)), "main")

    def test_merge_to_main_success_and_checkout_failure(self):
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.git("commit", "-am", "fix")
        self.git("checkout", "main")
        ok, _detail = gatekeeper.merge_to_main(str(self.repo), "fix/T-1")
        self.assertTrue(ok)
        self.assertIn("VALUE = 2", (self.repo / "app.py").read_text(encoding="utf-8"))
        ok, detail = gatekeeper.merge_to_main(
            str(self.repo), "fix/T-1", base_branch="no-such-branch")
        self.assertFalse(ok)
        self.assertIn("checkout failed", detail)

    def test_merge_abort_failure_is_reported_in_detail(self):
        results = [
            SimpleNamespace(returncode=0, stdout="", stderr=""),       # checkout
            SimpleNamespace(returncode=1, stdout="conflict", stderr=""),  # merge
            SimpleNamespace(returncode=1, stdout="", stderr="no merge"),  # abort
        ]
        with mock.patch.object(gatekeeper, "git", side_effect=results):
            ok, detail = gatekeeper.merge_to_main(
                str(self.repo), "fix/T-1", base_branch="main")
        self.assertFalse(ok)
        self.assertIn("merge --abort also failed: no merge", detail)

    def test_gate_and_merge_tests_failed(self):
        (self.repo / "test_app.py").write_text(
            "import unittest\n\n\n"
            "class AppTests(unittest.TestCase):\n"
            "    def test_bad(self):\n"
            "        self.assertTrue(False)\n",
            encoding="utf-8")
        events = []
        with mock.patch.object(fixer.importlib.util, "find_spec", return_value=None):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1",
                log=lambda event, **fields: events.append(event))
        self.assertEqual(result["reason"], "tests_failed")
        self.assertEqual(events, ["gate.tests_failed"])

    def test_gate_and_merge_gate_error_and_quality_gate_failed(self):
        events = []
        log = lambda event, **fields: events.append(event)  # noqa: E731
        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "quality_gate_ok",
                                  side_effect=RuntimeError("sonar down")):
            result = gatekeeper.gate_and_merge(str(self.repo), "fix/T-1", log=log)
        self.assertEqual(result, {"ok": False, "reason": "gate_error",
                                  "detail": "sonar down"})
        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "quality_gate_ok", return_value=False), \
                mock.patch.object(gatekeeper, "gate_configured", return_value=True):
            result = gatekeeper.gate_and_merge(str(self.repo), "fix/T-1", log=log)
        self.assertEqual(result["reason"], "quality_gate_failed")
        self.assertEqual(events, ["gate.tests_passed", "gate.error",
                                  "gate.tests_passed", "gate.blocked"])

    def test_gate_and_merge_merged_and_merge_failed(self):
        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "quality_gate_ok", return_value=True), \
                mock.patch.object(gatekeeper, "merge_to_main",
                                  return_value=(True, "merged ok")):
            result = gatekeeper.gate_and_merge(str(self.repo), "fix/T-1")  # no log
        self.assertEqual(result, {"ok": True, "reason": "merged",
                                  "detail": "merged ok"})
        events = []
        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "quality_gate_ok", return_value=True), \
                mock.patch.object(gatekeeper, "merge_to_main",
                                  return_value=(False, "conflict")):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1",
                log=lambda event, **fields: events.append(event))
        self.assertEqual(result["reason"], "merge_failed")
        self.assertIn("gate.merge_failed", events)


class FixerEdgeTests(GitRepoCase):
    def setUp(self):
        super().setUp()
        ledger.add_ticket(self.db, "T-1", "smell", file="app.py", line=1)

    def fix(self, tirion_cmd, **kwargs):
        return fixer.fix_next(self.db, repo_dir=self.repo,
                              tirion_cmd=tirion_cmd, **kwargs)

    def test_branch_name_slug_edges(self):
        self.assertEqual(fixer.branch_name("a/b c:d"), "fix/a-b-c-d")
        self.assertEqual(fixer.branch_name("///"), "fix/ticket")
        self.assertEqual(fixer.branch_name("..T-1.."), "fix/T-1")
        self.assertEqual(fixer.branch_name(42), "fix/42")

    def test_build_prompt_unknown_file_and_fallbacks(self):
        prompt = fixer.build_prompt({"id": "T-9", "title": "mystery"})
        self.assertIn("Location: unknown file", prompt)
        self.assertIn("Rule: n/a", prompt)
        self.assertIn("Message: mystery", prompt)

    def test_run_tests_no_tests_and_failing_root(self):
        empty = self.root / "empty"
        empty.mkdir()
        with mock.patch.object(fixer.importlib.util, "find_spec", return_value=None):
            self.assertEqual(fixer.run_tests(empty), (0, "no tests found"))
            (self.repo / "test_app.py").write_text(
                "import unittest\n\n\n"
                "class AppTests(unittest.TestCase):\n"
                "    def test_bad(self):\n"
                "        self.assertTrue(False)\n",
                encoding="utf-8")
            code, output = fixer.run_tests(self.repo)
        self.assertNotEqual(code, 0)
        self.assertIn("rc=", output)

    def test_run_tests_prefers_pytest_when_importable(self):
        proc = SimpleNamespace(returncode=0, stdout="1 passed\n", stderr="")
        with mock.patch.object(fixer.importlib.util, "find_spec",
                               return_value=object()), \
                mock.patch.object(fixer, "run", return_value=proc) as run:
            code, output = fixer.run_tests(self.repo)
        self.assertEqual((code, output), (0, "1 passed"))
        self.assertIn("pytest", run.call_args[0][0])

    def test_commits_ahead_guards_and_real_count(self):
        self.assertEqual(fixer._commits_ahead(self.repo, None, "fix/T-1"), 0)
        self.assertEqual(fixer._commits_ahead(self.repo, "main", "main"), 0)
        self.assertEqual(fixer._commits_ahead(self.repo, "main", "nope"), 0)
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.git("commit", "-am", "fix")
        self.assertEqual(fixer._commits_ahead(self.repo, "main", "fix/T-1"), 1)

    def test_default_base_master_and_none(self):
        self.git("branch", "-m", "main", "master")
        self.assertEqual(fixer._default_base(self.repo), "master")
        self.git("branch", "-m", "master", "trunk")
        self.assertIsNone(fixer._default_base(self.repo))

    def test_fix_next_idle_queue(self):
        empty_db = str(self.root / "empty.db")
        events = []
        result = fixer.fix_next(empty_db, repo_dir=self.repo,
                                log=lambda e, **f: events.append(e))
        self.assertIsNone(result)
        self.assertEqual(events, ["fixer.idle"])

    def test_fix_next_fresh_branch_success(self):
        agent = self.write_agent(
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n")
        result = self.fix(agent)
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "fix/T-1")
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "claimed")

    def test_fix_next_agent_failed_and_agent_error(self):
        agent = self.write_agent("raise SystemExit(3)\n")
        result = self.fix(agent)
        self.assertEqual((result["ok"], result["reason"]), (False, "agent_failed"))
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "failed")
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        ledger.add_ticket(self.db, "T-2", "second")
        result = self.fix("/nonexistent/nm-agent-xyz")
        self.assertEqual((result["ok"], result["reason"]), (False, "agent_error"))

    def test_fix_next_no_changes_and_tests_failed(self):
        result = self.fix(self.write_agent("pass\n"))
        self.assertEqual(result["reason"], "no_changes")
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "failed")
        self.git("checkout", "main")
        ledger.add_ticket(self.db, "T-2", "second")
        breaker = self.write_agent(
            "with open('test_app.py', 'w', encoding='utf-8') as fh:\n"
            "    fh.write('import unittest\\n\\n\\nclass T(unittest.TestCase):\\n'"
            "             '    def test_bad(self):\\n        self.assertTrue(False)\\n')\n",
            name="breaker.py")
        result = self.fix(breaker)
        self.assertEqual(result["reason"], "tests_failed")

    def test_fix_next_reused_commit_counts_without_new_changes(self):
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.git("commit", "-am", "earlier fix")
        self.git("checkout", "main")
        events = []
        result = self.fix(self.write_agent("pass\n"),
                          log=lambda e, **f: events.append((e, f)))
        self.assertTrue(result["ok"], result)
        self.assertIn(("fixer.committed", {"ticket": "T-1", "branch": "fix/T-1",
                                            "reused_commit": True}), events)
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "claimed")

    def test_fix_next_commit_failure(self):
        # Simulate `git commit` failing (e.g. a rejecting pre-commit hook)
        # while every other git call runs for real.
        real_git = fixer.git

        def failing_commit(repo_dir, *args):
            if args[:1] == ("commit",):
                return SimpleNamespace(returncode=1, stdout="",
                                       stderr="hook rejected")
            return real_git(repo_dir, *args)

        agent = self.write_agent(
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n")
        with mock.patch.object(fixer, "git", side_effect=failing_commit):
            result = self.fix(agent)
        self.assertEqual((result["ok"], result["reason"]),
                         (False, "commit_failed"))
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "failed")

    def test_heartbeat_renews_and_swallows_errors(self):
        calls = []

        def flaky_renew(db, ticket_id, lease):
            calls.append(ticket_id)
            if len(calls) == 1:
                raise RuntimeError("db busy")
            return True

        with mock.patch.object(fixer.ledger, "renew_lease", side_effect=flaky_renew):
            with fixer._Heartbeat(self.db, "T-1", 900, 0.005):
                deadline = time.time() + 2
                while len(calls) < 2 and time.time() < deadline:
                    time.sleep(0.01)
        self.assertGreaterEqual(len(calls), 2)

    def test_invoke_agent_uses_env_command_and_prompt(self):
        agent = self.write_agent(
            "import sys\nprint(' '.join(sys.argv[1:]))\n", name="echo_agent.py")
        with mock.patch.dict(os.environ, {"TIRION_CMD": agent}):
            proc = fixer.invoke_agent(
                {"id": "T-1", "title": "smell", "file": "app.py", "line": 1},
                repo_dir=self.repo)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--prompt", proc.stdout)
        self.assertIn("Ticket: T-1", proc.stdout)


class LedgerRollbackTests(TempDbCase):
    def test_claim_branch_callable_error_rolls_back(self):
        ledger.add_ticket(self.db, "T-1", "smell")

        def bad_branch(_ticket_id):
            raise RuntimeError("slug exploded")

        with self.assertRaises(RuntimeError):
            ledger.claim_next(self.db, branch=bad_branch)
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual((row["status"], row["attempts"]), ("open", 0))

    def test_recover_error_rolls_back(self):
        ledger.add_ticket(self.db, "T-1", "smell")
        ledger.claim_next(self.db, lease_seconds=30)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tickets SET lease_until = ? WHERE id = 'T-1'",
                         (time.time() - 5,))
        with self.assertRaises(ValueError):
            ledger.recover_expired(self.db, max_attempts="not-a-number")
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "claimed")


class ChroniclerEdgeTests(TempDbCase):
    def test_report_all_sections_and_escaping(self):
        ledger.add_ticket(self.db, "T-1", "done | pipe\nnewline",
                          file="app.py", line=3)
        ledger.add_ticket(self.db, "T-2", "failed one")
        ledger.add_ticket(self.db, "T-3", "stuck one")
        ledger.add_ticket(self.db, "T-4", "pending one")
        ledger.mark_done(self.db, "T-1")
        ledger.mark_failed(self.db, "T-2")  # empty note falls back to status
        ledger.mark_escalated(self.db, "T-3", "needs human")
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        for section in ("## Fixed", "## Failed", "## Escalated (needs a human)",
                        "## Outstanding"):
            self.assertIn(section, text)
        self.assertIn("done \\| pipe newline", text)
        self.assertIn("| T-2 | failed one | - | failed |", text)
        self.assertIn("needs human", text)


class SampleCalcTests(unittest.TestCase):
    def test_safe_divide(self):
        self.assertEqual(safe_divide(6, 3), 2.0)
        self.assertIsNone(safe_divide(1, 0))
        self.assertAlmostEqual(safe_divide(1, 4), 0.25)

    def test_default_list_is_not_shared_and_total_empty(self):
        first, second = add_item(1), add_item(2)
        self.assertEqual((first, second), ([1], [2]))
        self.assertEqual(total([]), 0)


if __name__ == "__main__":
    unittest.main()
