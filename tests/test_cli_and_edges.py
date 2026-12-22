"""CLI surface and error-path tests.

The resilience suite covers the happy paths of the ledger/gate/fixer core;
this file covers what an operator actually runs (scout/status/report/
run-one/run-loop/recover, argument parsing, exit codes) plus the failure
branches that must fail closed: gate ERROR/timeout, merge checkout/abort
failures, agent error/failure, no-change and commit-failure fixes, and
ledger rollback on error.
"""
import ast
import contextlib
import hashlib
import inspect
import http.client
import io
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
import typing
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from night_medic import (
    __version__, budget, chronicler, cli, fixer, gatekeeper, ledger, scout
)
from sample_target.calc import add_item, safe_divide, total

ENV_KEYS = (
    "SONAR_TOKEN", "SONAR_PROJECT_KEY", "NM_ALLOW_NO_GATE",
    "NM_BUDGET_CNY", "NM_TICKET_RESERVE_CNY", "NM_AGENT_TIMEOUT_SECONDS",
    "TIRION_CMD",
    "NM_LOG_PATH",
    "NM_LOG_MAX_BYTES",
    "NM_CHECKPOINT_MINUTES",
    "NM_STOP_FILE",
    "NM_SKIP_GATE_TESTS",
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
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        ]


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
        proc = subprocess.run(["git", *args],  # noqa: S603, S607 - fixed argv list, no shell; git from PATH
                              cwd=self.repo, text=True, capture_output=True)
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

    def test_every_function_is_fully_type_annotated(self):
        functions = [
            obj for name, obj in inspect.getmembers(cli, inspect.isfunction)
            if obj.__module__ == cli.__name__
        ]
        self.assertTrue(functions)
        for func in functions:
            with self.subTest(func=func.__qualname__):
                hints = typing.get_type_hints(func)
                self.assertIn("return", hints)
                self.assertIsNot(hints["return"], typing.Any)
                for param in inspect.signature(func).parameters.values():
                    if param.name in ("self", "cls"):
                        continue
                    self.assertIn(param.name, hints)
                    self.assertIsNot(param.annotation, inspect.Parameter.empty)

    def test_every_nested_function_is_type_annotated(self):
        tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
        defs = [node for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.assertTrue(defs)
        for node in defs:
            with self.subTest(func=node.name):
                self.assertIsNotNone(node.returns)
                for arg in (*node.args.posonlyargs, *node.args.args,
                            *node.args.kwonlyargs):
                    if arg.arg in ("self", "cls"):
                        continue
                    self.assertIsNotNone(arg.annotation)
                if node.args.vararg is not None:
                    self.assertIsNotNone(node.args.vararg.annotation)
                if node.args.kwarg is not None:
                    self.assertIsNotNone(node.args.kwarg.annotation)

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

    def test_add_ticket_cli_records_blocked_by_and_rejects_duplicate(self):
        rc, out, _ = capture(cli.main, [
            "add-ticket", "--db", self.db, "--id", "T-2",
            "--title", "blocked ticket", "--file", "app.py", "--line", "3",
            "--severity", "major", "--blocked-by", "T-1"])
        self.assertEqual(rc, 0)
        self.assertIn("T-2", out)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["T-2"]["blocked_by"], "T-1")
        self.assertEqual(tickets["T-2"]["severity"], "MAJOR")
        rc, _out, err = capture(cli.main, [
            "add-ticket", "--db", self.db, "--id", "T-2",
            "--title", "duplicate"])
        self.assertEqual(rc, 2)
        self.assertIn("already exists", err)

    def test_add_ticket_cli_inserts_open_ticket_with_all_fields(self):
        rc, out, err = capture(cli.main, [
            "add-ticket", "--db", self.db, "--id", "T-9",
            "--title", "manual ticket", "--file", "app.py", "--line", "7",
            "--message", "fix this", "--rule", "python:S1",
            "--severity", "critical"])
        self.assertEqual(rc, 0, err)
        self.assertIn("T-9", out)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        ticket = tickets["T-9"]
        self.assertEqual(ticket["status"], "open")
        self.assertEqual(ticket["title"], "manual ticket")
        self.assertEqual(ticket["file"], "app.py")
        self.assertEqual(ticket["line"], 7)
        self.assertEqual(ticket["message"], "fix this")
        self.assertEqual(ticket["rule"], "python:S1")
        self.assertEqual(ticket["severity"], "CRITICAL")

    def test_prioritize_cli_sets_priority_and_rejects_unknown(self):
        ledger.add_ticket(self.db, "T-1", "blocker", severity="BLOCKER")
        ledger.add_ticket(self.db, "T-2", "info", severity="INFO")
        rc, out, _ = capture(cli.main, [
            "prioritize", "--db", self.db, "T-2", "10"])
        self.assertEqual(rc, 0)
        self.assertIn("T-2", out)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["T-2"]["priority"], 10)
        self.assertEqual(ledger.claim_next(self.db)["id"], "T-2")
        rc, _out, err = capture(cli.main, [
            "prioritize", "--db", self.db, "missing", "1"])
        self.assertEqual(rc, 2)
        self.assertIn("not found", err)
        rc, _out, err = capture(cli.main, [
            "prioritize", "--db", self.db, "T-1", "-1"])
        self.assertEqual(rc, 2)
        self.assertIn(">= 0", err)

    def test_scout_fixture_stores_blocked_by(self):
        fixture = self.root / "issues.json"
        fixture.write_text(json.dumps({"issues": [
            {"id": "T-2", "title": "blocked", "file": "app.py", "line": 1,
             "blocked_by": "T-1"},
        ]}), encoding="utf-8")
        rc, _out, _ = capture(cli.cmd_scout, self.scout_args(fixture=str(fixture)))
        self.assertEqual(rc, 0)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["T-2"]["blocked_by"], "T-1")

    def test_scout_project_source_label_and_sonar_flag(self):
        issue = {"id": "S-1", "title": "t", "file": "a.py", "line": 1,
                 "message": "m", "rule": "r"}
        with mock.patch.object(
            cli.scout, "fetch_issues", return_value=[issue]
        ) as fetch:
            rc, out, _ = capture(
                cli.cmd_scout, self.scout_args(project="proj", sonar=True))
        self.assertEqual(rc, 0)
        self.assertIn("from sonar", out)
        fetch.assert_called_once_with(
            project_key="proj", fixture_path=None, force_sonar=True)

    def test_scout_stores_severity_from_fixture_and_sonar(self):
        fixture = self.root / "issues.json"
        fixture.write_text(json.dumps({"issues": [
            {"id": "NM-1", "title": "smell", "file": "app.py", "line": 4,
             "severity": "BLOCKER"},
        ]}), encoding="utf-8")
        rc, _out, _ = capture(cli.cmd_scout, self.scout_args(fixture=str(fixture)))
        self.assertEqual(rc, 0)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["NM-1"]["severity"], "BLOCKER")
        issue = {"id": "S-1", "title": "t", "file": "a.py", "line": 1,
                 "message": "m", "rule": "r", "severity": "CRITICAL"}
        with mock.patch.object(cli.scout, "fetch_issues", return_value=[issue]):
            rc, _out, _ = capture(
                cli.cmd_scout, self.scout_args(project="proj", sonar=True))
        self.assertEqual(rc, 0)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["S-1"]["severity"], "CRITICAL")

    def test_scout_sonar_title_falls_back_to_truncated_message_line(self):
        long_msg = "x" * 300
        issues = [
            {"id": "S-1", "file": "a.py", "line": 1,
             "message": "First line of message\nSecond line here",
             "rule": "python:S1"},
            {"id": "S-2", "file": "b.py", "line": 2,
             "message": long_msg, "rule": "python:S2"},
            {"id": "S-3", "title": "Explicit title", "file": "c.py",
             "line": 3, "message": "Ignored message", "rule": "python:S3"},
        ]
        issues = [cli.scout._normalize(raw) for raw in issues]
        with mock.patch.object(cli.scout, "fetch_issues", return_value=issues):
            rc, _out, _ = capture(
                cli.cmd_scout, self.scout_args(project="proj", sonar=True))
        self.assertEqual(rc, 0)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["S-1"]["title"], "First line of message")
        self.assertEqual(tickets["S-2"]["title"], long_msg[:120])
        self.assertEqual(tickets["S-3"]["title"], "Explicit title")

    def test_scout_refreshes_only_open_tickets(self):
        ledger.add_ticket(self.db, "T-1", "old title", file="old.py", line=1,
                          message="old message", rule="old:rule", severity="INFO")
        for ticket_id in ("T-2", "T-3", "T-4"):
            ledger.add_ticket(self.db, ticket_id, "old title", file="old.py",
                              line=1, message="old message", rule="old:rule",
                              severity="INFO")
        ledger.mark_done(self.db, "T-2")
        ledger.mark_failed(self.db, "T-3")
        ledger.mark_escalated(self.db, "T-4")
        fixture = self.root / "issues.json"
        fixture.write_text(json.dumps({"issues": [
            {"id": "T-1", "title": "new title", "file": "new.py", "line": 7,
             "message": "new message", "rule": "new:rule", "severity": "BLOCKER"},
            {"id": "T-2", "title": "new title", "file": "new.py", "line": 7,
             "message": "new message", "rule": "new:rule", "severity": "BLOCKER"},
            {"id": "T-3", "title": "new title", "file": "new.py", "line": 7,
             "message": "new message", "rule": "new:rule", "severity": "BLOCKER"},
            {"id": "T-4", "title": "new title", "file": "new.py", "line": 7,
             "message": "new message", "rule": "new:rule", "severity": "BLOCKER"},
        ]}), encoding="utf-8")
        rc, out, _ = capture(cli.cmd_scout, self.scout_args(fixture=str(fixture)))
        self.assertEqual(rc, 0)
        self.assertIn("added 0 new ticket(s)", out)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets["T-1"]["title"], "new title")
        self.assertEqual(tickets["T-1"]["file"], "new.py")
        self.assertEqual(tickets["T-1"]["line"], 7)
        self.assertEqual(tickets["T-1"]["message"], "new message")
        self.assertEqual(tickets["T-1"]["rule"], "new:rule")
        self.assertEqual(tickets["T-1"]["severity"], "BLOCKER")
        self.assertEqual(tickets["T-1"]["status"], "open")
        for ticket_id, status in (("T-2", "done"), ("T-3", "failed"),
                                  ("T-4", "escalated")):
            ticket = tickets[ticket_id]
            self.assertEqual(ticket["status"], status)
            self.assertEqual(ticket["title"], "old title")
            self.assertEqual(ticket["file"], "old.py")
            self.assertEqual(ticket["line"], 1)
            self.assertEqual(ticket["message"], "old message")
            self.assertEqual(ticket["rule"], "old:rule")
            self.assertEqual(ticket["severity"], "INFO")

    def test_scout_cli_filters_fixture_by_min_severity_and_types(self):
        fixture = self.root / "issues.json"
        fixture.write_text(json.dumps({"issues": [
            {"id": "B-1", "title": "bug", "file": "app.py", "line": 1,
             "severity": "BLOCKER", "type": "BUG"},
            {"id": "C-1", "title": "smell", "file": "app.py", "line": 2,
             "severity": "CRITICAL", "type": "CODE_SMELL"},
            {"id": "M-1", "title": "smell", "file": "app.py", "line": 3,
             "severity": "MAJOR", "type": "CODE_SMELL"},
            {"id": "V-1", "title": "vuln", "file": "app.py", "line": 4,
             "severity": "MINOR", "type": "VULNERABILITY"},
        ]}), encoding="utf-8")
        rc, out, _ = capture(cli.cmd_scout, self.scout_args(
            fixture=str(fixture), min_severity="CRITICAL", types="BUG,CODE_SMELL"))
        self.assertEqual(rc, 0)
        self.assertIn("scouted 2 issue(s) from fixture, added 2", out)
        tickets = {t["id"] for t in ledger.list_tickets(self.db)}
        self.assertEqual(tickets, {"B-1", "C-1"})

    def test_scout_cli_forwards_filters_to_fetch_issues(self):
        issue = {"id": "S-1", "title": "t", "file": "a.py", "line": 1,
                 "message": "m", "rule": "r"}
        with mock.patch.object(
            cli.scout, "fetch_issues", return_value=[issue]
        ) as fetch:
            rc, _out, _ = capture(cli.cmd_scout, self.scout_args(
                project="proj", sonar=True, min_severity="MAJOR",
                types="BUG"))
        self.assertEqual(rc, 0)
        fetch.assert_called_once_with(
            project_key="proj", fixture_path=None, force_sonar=True,
            min_severity="MAJOR", types="BUG")

    def test_scout_cli_forwards_branch_to_fetch_issues(self):
        issue = {"id": "S-1", "title": "t", "file": "a.py", "line": 1,
                 "message": "m", "rule": "r"}
        with mock.patch.object(
            cli.scout, "fetch_issues", return_value=[issue]
        ) as fetch:
            rc, _out, _ = capture(cli.cmd_scout, self.scout_args(
                project="proj", sonar=True, branch="feature-x"))
        self.assertEqual(rc, 0)
        fetch.assert_called_once_with(
            project_key="proj", fixture_path=None, force_sonar=True,
            branch="feature-x")

    def test_scout_ruff_file_imports_findings_idempotently(self):
        ruff = self.root / "ruff.json"
        ruff.write_text(json.dumps([
            {"code": "F401", "filename": "app.py",
             "location": {"row": 4, "column": 8},
             "message": "`os` imported but unused"},
            {"code": "E501", "filename": "app.py",
             "location": {"row": 9, "column": 1},
             "message": "Line too long"},
        ]), encoding="utf-8")
        rc, out, _ = capture(cli.cmd_scout,
                             self.scout_args(ruff_file=str(ruff)))
        self.assertEqual(rc, 0)
        self.assertIn("scouted 2 issue(s) from ruff, added 2", out)
        rc, out, _ = capture(cli.cmd_scout,
                             self.scout_args(ruff_file=str(ruff)))
        self.assertEqual(rc, 0)
        self.assertIn("added 0 new ticket(s)", out)
        tickets = ledger.list_tickets(self.db)
        self.assertEqual(len(tickets), 2)
        by_rule = {ticket["rule"]: ticket for ticket in tickets}
        f401 = by_rule["F401"]
        self.assertEqual(f401["file"], "app.py")
        self.assertEqual(f401["line"], 4)
        self.assertEqual(f401["message"], "`os` imported but unused")
        self.assertEqual(f401["title"], "`os` imported but unused")

    def test_scout_cli_forwards_ruff_file(self):
        issue = {"id": "R-1", "title": "t", "file": "a.py", "line": 1,
                 "message": "m", "rule": "F401"}
        with mock.patch.object(
            cli.scout, "fetch_issues", return_value=[issue]
        ) as fetch:
            rc, out, _ = capture(cli.cmd_scout,
                                 self.scout_args(ruff_file="ruff.json"))
        self.assertEqual(rc, 0)
        self.assertIn("from ruff", out)
        fetch.assert_called_once_with(
            project_key=None, fixture_path=None, force_sonar=False,
            ruff_path="ruff.json")

    def test_scout_jsonl_file_imports_and_skips_malformed_lines(self):
        jsonl = self.root / "issues.jsonl"
        jsonl.write_text(
            json.dumps({"id": "J-1", "title": "t1", "file": "app.py",
                        "line": 4, "message": "m1", "rule": "R1",
                        "severity": "MAJOR"}) + "\n"
            + "\n"
            + "{broken\n"
            + json.dumps({"id": "J-2", "title": "t2", "file": "app.py",
                          "line": 9, "message": "m2", "rule": "R2",
                          "severity": "CRITICAL"}) + "\n",
            encoding="utf-8",
        )
        rc, out, err = capture(cli.cmd_scout,
                               self.scout_args(jsonl_file=str(jsonl)))
        self.assertEqual(rc, 0)
        self.assertIn("scouted 2 issue(s) from jsonl, added 2", out)
        self.assertIn("line 3", err)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertEqual(set(tickets), {"J-1", "J-2"})
        self.assertEqual(tickets["J-1"]["line"], 4)
        self.assertEqual(tickets["J-1"]["severity"], "MAJOR")
        self.assertEqual(tickets["J-2"]["message"], "m2")
        rc, out, _ = capture(cli.cmd_scout,
                             self.scout_args(jsonl_file=str(jsonl)))
        self.assertEqual(rc, 0)
        self.assertIn("added 0 new ticket(s)", out)  # re-scout never duplicates

    def test_scout_jsonl_generates_ids_and_defaults_bad_line(self):
        jsonl = self.root / "issues.jsonl"
        jsonl.write_text(
            json.dumps({"file": "app.py", "line": "not-a-number",
                        "message": "first line\nsecond line", "rule": "R9"})
            + "\n",
            encoding="utf-8",
        )
        rc, out, _ = capture(cli.cmd_scout,
                             self.scout_args(jsonl_file=str(jsonl)))
        self.assertEqual(rc, 0)
        self.assertIn("scouted 1 issue(s) from jsonl, added 1", out)
        expected_id = hashlib.sha256(
            b"app.py:R9:0:first line\nsecond line"
        ).hexdigest()[:12]
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertIn(expected_id, tickets)
        ticket = tickets[expected_id]
        self.assertEqual(ticket["line"], 0)
        self.assertEqual(ticket["title"], "first line")

    def test_scout_cli_forwards_jsonl_file(self):
        issue = {"id": "J-1", "title": "t", "file": "a.py", "line": 1,
                 "message": "m", "rule": "R1"}
        with mock.patch.object(
            cli.scout, "fetch_issues", return_value=[issue]
        ) as fetch:
            rc, out, _ = capture(cli.cmd_scout,
                                 self.scout_args(jsonl_file="issues.jsonl"))
        self.assertEqual(rc, 0)
        self.assertIn("from jsonl", out)
        fetch.assert_called_once_with(
            project_key=None, fixture_path=None, force_sonar=False,
            jsonl_path="issues.jsonl")

    def test_scout_value_error_is_exit_2_not_traceback(self):
        with mock.patch.object(
                cli.scout, "fetch_issues",
                side_effect=ValueError("project_key is required")):
            rc, _out, err = capture(cli.cmd_scout, self.scout_args(sonar=True))
        self.assertEqual(rc, 2)
        self.assertIn("scout: project_key is required", err)
        self.assertEqual(ledger.list_tickets(self.db), [])

    def test_every_scout_function_is_fully_type_annotated(self):
        functions = [
            obj for name, obj in inspect.getmembers(scout, inspect.isfunction)
            if obj.__module__ == scout.__name__
        ]
        self.assertTrue(functions)
        for func in functions:
            with self.subTest(func=func.__qualname__):
                hints = typing.get_type_hints(func)
                self.assertIn("return", hints)
                self.assertIsNot(hints["return"], typing.Any)
                for param in inspect.signature(func).parameters.values():
                    if param.name in ("self", "cls"):
                        continue
                    self.assertIn(param.name, hints)
                    self.assertIsNot(param.annotation, inspect.Parameter.empty)

    def test_every_scout_nested_function_is_type_annotated(self):
        tree = ast.parse(Path(scout.__file__).read_text(encoding="utf-8"))
        defs = [node for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.assertTrue(defs)
        for node in defs:
            with self.subTest(func=node.name):
                self.assertIsNotNone(node.returns)
                for arg in (*node.args.posonlyargs, *node.args.args,
                            *node.args.kwonlyargs):
                    if arg.arg in ("self", "cls"):
                        continue
                    self.assertIsNotNone(arg.annotation)
                if node.args.vararg is not None:
                    self.assertIsNotNone(node.args.vararg.annotation)
                if node.args.kwarg is not None:
                    self.assertIsNotNone(node.args.kwarg.annotation)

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

    def test_status_surfaces_remaining_headroom_and_affordable_calls(self):
        ledger.add_ticket(self.db, "T-1", "open one")
        ledger.add_cost(self.db, "T-1", 1.25)
        env = {"NM_BUDGET_CNY": "20.00", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            rc, out, _ = capture(cli.cmd_status,
                                 SimpleNamespace(db=self.db, repo="."))
        self.assertEqual(rc, 0)
        self.assertIn("remaining: ¥18.75", out)
        self.assertIn("affordable calls: 37", out)

    def test_status_since_windows_spend_by_date(self):
        ledger.add_ticket(self.db, "T-1", "old")
        ledger.add_ticket(self.db, "T-2", "recent")
        ledger.add_cost(self.db, "T-1", 1.00)
        ledger.add_cost(self.db, "T-2", 2.50)
        old = datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()
        new = datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp()
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tickets SET updated_at = ? WHERE id = 'T-1'", (old,))
            conn.execute("UPDATE tickets SET updated_at = ? WHERE id = 'T-2'", (new,))
        rc, out, _ = capture(
            cli.main, ["status", "--db", self.db, "--since", "2024-06-01"])
        self.assertEqual(rc, 0)
        self.assertIn("cost: ¥3.50", out)
        self.assertIn("cost since 2024-06-01: ¥2.50", out)
        rc, out, _ = capture(
            cli.main, ["status", "--db", self.db, "--since", "2026-01-01"])
        self.assertEqual(rc, 0)
        self.assertIn("cost since 2026-01-01: ¥0.00", out)

    def test_status_rejects_bad_since_date(self):
        rc, _out, err = capture(
            cli.main, ["status", "--db", self.db, "--since", "not-a-date"])
        self.assertEqual(rc, 2)
        self.assertIn("YYYY-MM-DD", err)
        with self.assertRaises(ValueError) as ctx:
            cli._since_epoch("not-a-date")
        self.assertIsInstance(ctx.exception.__cause__, ValueError)

    def test_status_fails_closed_when_reserve_exceeds_cap(self):
        env = {"NM_BUDGET_CNY": "0.25", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env), self.assertRaises(ValueError):
            capture(cli.cmd_status, SimpleNamespace(db=self.db, repo="."))

    def test_status_json_includes_version_and_counts(self):
        ledger.add_ticket(self.db, "T-1", "open one")
        ledger.add_ticket(self.db, "T-2", "done one")
        ledger.mark_done(self.db, "T-2")
        ledger.add_cost(self.db, "T-2", 1.25)
        rc, out, _ = capture(cli.main, ["status", "--db", self.db, "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["version"], __version__)
        self.assertEqual(payload["counts"]["open"], 1)
        self.assertEqual(payload["counts"]["done"], 1)
        self.assertEqual(payload["counts"]["claimed"], 0)
        self.assertAlmostEqual(payload["cost"], 1.25)

    def test_status_json_since_includes_window(self):
        ledger.add_ticket(self.db, "T-1", "old")
        ledger.add_ticket(self.db, "T-2", "recent")
        ledger.add_cost(self.db, "T-1", 1.00)
        ledger.add_cost(self.db, "T-2", 2.50)
        old = datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()
        new = datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp()
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tickets SET updated_at = ? WHERE id = 'T-1'", (old,))
            conn.execute("UPDATE tickets SET updated_at = ? WHERE id = 'T-2'", (new,))
        rc, out, _ = capture(
            cli.main,
            ["status", "--db", self.db, "--since", "2024-06-01", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["version"], __version__)
        self.assertEqual(payload["since"], "2024-06-01")
        self.assertAlmostEqual(payload["spent_since"], 2.50)

    def test_cli_version_flag_prints_version(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                self.assertRaises(SystemExit) as ctx:
            cli.main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), __version__)

    def test_list_prints_aligned_table_and_filters(self):
        ledger.add_ticket(self.db, "T-1", "fix smell", file="app.py",
                          severity="MAJOR")
        ledger.add_ticket(self.db, "T-2", "fix bug", file="lib/x.py",
                          severity="CRITICAL")
        ledger.mark_done(self.db, "T-2")
        rc, out, _ = capture(cli.main, ["list", "--db", self.db])
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(
            lines[0].split(), ["id", "status", "severity", "file", "title"]
        )
        self.assertIn("T-1", out)
        self.assertIn("T-2", out)
        self.assertIn("app.py", out)
        self.assertIn("fix smell", out)
        # Columns line up under the header.
        self.assertTrue(lines[1].startswith("T-1"))
        self.assertEqual(lines[1].index("MAJOR"), lines[0].index("severity"))
        rc, out, _ = capture(
            cli.main, ["list", "--db", self.db, "--status", "done"])
        self.assertEqual(rc, 0)
        self.assertIn("T-2", out)
        self.assertNotIn("T-1", out)
        rc, out, _ = capture(
            cli.main, ["list", "--db", self.db, "--severity", "major"])
        self.assertEqual(rc, 0)
        self.assertIn("T-1", out)
        self.assertNotIn("T-2", out)
        rc, out, _ = capture(
            cli.main, ["list", "--db", self.db, "--status", "open",
                       "--severity", "CRITICAL"])
        self.assertEqual(rc, 0)
        self.assertNotIn("T-1", out)
        self.assertNotIn("T-2", out)
        rc, out, _ = capture(
            cli.main, ["list", "--db", self.db, "--limit", "1"])
        self.assertEqual(rc, 0)
        self.assertIn("T-1", out)
        self.assertNotIn("T-2", out)
        rc, out, _ = capture(
            cli.main, ["list", "--db", self.db, "--limit", "1",
                       "--offset", "1"])
        self.assertEqual(rc, 0)
        self.assertNotIn("T-1", out)
        self.assertIn("T-2", out)
        rc, out, _ = capture(
            cli.main, ["list", "--db", self.db, "--severity", "BLOCKER",
                       "--limit", "1"])
        self.assertEqual(rc, 0)
        self.assertNotIn("T-1", out)
        self.assertNotIn("T-2", out)

    def test_stale_lists_open_tickets_not_seen_recently(self):
        ledger.add_ticket(self.db, "T-OLD", "ancient", file="old.py")
        ledger.add_ticket(self.db, "T-NEW", "fresh", file="new.py")
        ledger.add_ticket(self.db, "T-DONE", "closed", file="done.py")
        ledger.mark_done(self.db, "T-DONE")
        old = time.time() - 10 * 86400
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE tickets SET last_seen_at = ? WHERE id IN ('T-OLD', 'T-DONE')",
                (old,))
        rc, out, _ = capture(
            cli.main, ["stale", "--db", self.db, "--days", "5"])
        self.assertEqual(rc, 0)
        self.assertIn("T-OLD", out)
        self.assertIn("ancient", out)
        self.assertNotIn("T-NEW", out)
        self.assertNotIn("T-DONE", out)
        self.assertIn("1 stale open ticket(s)", out)
        rc, out, _ = capture(
            cli.main, ["stale", "--db", self.db, "--days", "30"])
        self.assertEqual(rc, 0)
        self.assertNotIn("T-OLD", out)
        self.assertIn("0 stale open ticket(s)", out)

    def test_stale_rejects_negative_days(self):
        rc, _out, err = capture(
            cli.main, ["stale", "--db", self.db, "--days", "-1"])
        self.assertEqual(rc, 2)
        self.assertIn("--days", err)

    def test_scout_refresh_updates_last_seen_at_of_open_tickets_only(self):
        for ticket_id in ("T-1", "T-2"):
            ledger.add_ticket(self.db, ticket_id, "old title")
        ledger.mark_done(self.db, "T-2")
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tickets SET last_seen_at = 1.0")
        fixture = self.root / "issues.json"
        fixture.write_text(json.dumps({"issues": [
            {"id": "T-1", "title": "new title"},
            {"id": "T-2", "title": "new title"},
        ]}), encoding="utf-8")
        rc, _out, _ = capture(cli.cmd_scout,
                              self.scout_args(fixture=str(fixture)))
        self.assertEqual(rc, 0)
        tickets = {t["id"]: t for t in ledger.list_tickets(self.db)}
        self.assertGreater(tickets["T-1"]["last_seen_at"], 1.0)
        self.assertEqual(tickets["T-2"]["last_seen_at"], 1.0)

    def test_report_command_writes_file_and_logs(self):
        ledger.add_ticket(self.db, "T-1", "smell")
        out_path = self.root / "reports" / "morning.md"
        rc, out, _ = capture(cli.cmd_report,
                             SimpleNamespace(db=self.db, repo=".", out=str(out_path)))
        self.assertEqual(rc, 0)
        self.assertIn("report written to", out)
        self.assertIn("Outstanding: 1", out_path.read_text(encoding="utf-8"))
        self.assertEqual(self.log_entries()[-1]["event"], "report.written")
    
    def test_report_command_html_option_writes_html_report(self):
        ledger.add_ticket(self.db, "T-1", "<b>smell</b>")
        out_path = self.root / "reports" / "morning.md"
        html_path = self.root / "reports" / "morning.html"
        rc, out, _ = capture(
            cli.cmd_report,
            SimpleNamespace(db=self.db, repo=".", out=str(out_path),
                            html=str(html_path)))
        self.assertEqual(rc, 0)
        self.assertIn("report written to", out)
        self.assertTrue(out_path.exists())
        self.assertTrue(html_path.exists())
        text = html_path.read_text(encoding="utf-8")
        self.assertIn("&lt;b&gt;smell&lt;/b&gt;", text)
        self.assertNotIn("<b>smell</b>", text)
        self.assertEqual(self.log_entries()[-1]["event"],
                         "report.html_written")

    def test_log_event_appends_sorted_jsonl(self):
        entry = cli.log_event("test.event", ticket="T-1", count=2)
        self.assertEqual(entry["event"], "test.event")
        self.assertIn("ts", entry)
        log_path = self.root / "logs" / "run.jsonl"
        lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[0])["ticket"], "T-1")

    def test_log_event_uses_default_path_without_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NM_LOG_PATH", None)
            cli.log_event("test.default")
        default = self.root / "logs" / "run.jsonl"
        self.assertTrue(default.exists())
        self.assertEqual(json.loads(default.read_text(encoding="utf-8"))["event"],
                         "test.default")

    def test_log_event_honors_absolute_nm_log_path_and_makes_parents(self):
        target = self.root / "nested" / "logs" / "events.jsonl"
        with mock.patch.dict(os.environ, {"NM_LOG_PATH": str(target)}):
            cli.log_event("test.override")
        self.assertTrue(target.exists())
        self.assertFalse((self.root / "logs" / "run.jsonl").exists())
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["event"],
                         "test.override")

    def test_log_event_honors_relative_nm_log_path(self):
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        with mock.patch.dict(os.environ, {"NM_LOG_PATH": "rel/dir/events.jsonl"}):
            cli.log_event("test.relative")
        target = self.root / "rel" / "dir" / "events.jsonl"
        self.assertTrue(target.exists())
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["event"],
                         "test.relative")

    def test_log_event_fsyncs_after_each_append(self):
        with mock.patch.object(cli.os, "fsync", wraps=os.fsync) as fsync:
            cli.log_event("test.first")
            cli.log_event("test.second")
        self.assertEqual(fsync.call_count, 2)
        lines = (self.root / "logs" / "run.jsonl").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["event"] for line in lines],
                         ["test.first", "test.second"])

    def test_log_event_rotates_when_file_exceeds_tiny_cap(self):
        first = cli.log_event("test.first", pad="x" * 80)
        self.assertTrue((self.root / "logs" / "run.jsonl").exists())
        with mock.patch.dict(os.environ, {"NM_LOG_MAX_BYTES": "50"}):
            second = cli.log_event("test.second")
        active = self.root / "logs" / "run.jsonl"
        rotated = self.root / "logs" / "run.jsonl.1"
        self.assertTrue(rotated.exists())
        self.assertEqual(
            json.loads(rotated.read_text(encoding="utf-8"))["event"], first["event"])
        self.assertEqual(
            json.loads(active.read_text(encoding="utf-8"))["event"], second["event"])

    def test_log_max_bytes_invalid_env_fails_closed(self):
        for raw in ("lots", "-1", "0", "nan", "inf"):
            with mock.patch.dict(os.environ, {"NM_LOG_MAX_BYTES": raw}):
                with self.assertRaises(ValueError, msg=raw) as ctx:
                    cli.log_event("test.invalid")
                if raw == "lots":
                    self.assertIsInstance(ctx.exception.__cause__, ValueError)


class CliExportImportTests(TempDbCase):
    def test_export_then_import_round_trip_via_cli(self):
        ledger.add_ticket(self.db, "T-1", "one", file="a.py", line=2)
        ledger.add_ticket(self.db, "T-2", "two")
        ledger.claim_next(self.db, branch="fix/T-1")
        ledger.add_cost(self.db, "T-1", 2.0)
        ledger.mark_done(self.db, "T-1", note="merged")
        backup = self.root / "tickets.json"

        rc, out, err = capture(cli.main, ["export", "--db", self.db,
                                          "--out", str(backup)])
        self.assertEqual(rc, 0, err)
        self.assertIn("exported 2 ticket(s)", out)
        self.assertTrue(backup.exists())

        other_db = str(self.root / "other.db")
        rc, out, err = capture(cli.main, ["import", "--db", other_db,
                                          "--in", str(backup)])
        self.assertEqual(rc, 0, err)
        self.assertIn("imported 2 ticket(s)", out)
        restored = {t["id"]: t for t in ledger.list_tickets(other_db)}
        self.assertEqual(restored["T-1"]["status"], "done")
        self.assertEqual(restored["T-1"]["attempts"], 1)
        self.assertEqual(restored["T-1"]["cost_cny"], 2.0)
        self.assertEqual(restored["T-2"]["status"], "open")

        # Re-importing the same backup is a no-op by id.
        rc, _, err = capture(cli.main, ["import", "--db", other_db,
                                        "--in", str(backup)])
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(ledger.list_tickets(other_db)), 2)

    def test_vacuum_cli_reports_size_before_and_after(self):
        ledger.add_ticket(self.db, "T-1", "one")
        rc, out, err = capture(cli.main, ["vacuum", "--db", self.db])
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertIn("before ", out)
        self.assertIn("after ", out)
        self.assertIn("vacuum.done", [e["event"] for e in self.log_entries()])
        self.assertEqual(
            [t["id"] for t in ledger.list_tickets(self.db)], ["T-1"]
        )

    def test_import_missing_or_invalid_file_is_exit_2(self):
        rc, out, err = capture(cli.main, ["import", "--db", self.db,
                                          "--in", str(self.root / "nope.json")])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("night-medic", err)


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

    def test_gate_rejection_note_includes_failing_condition_detail(self):
        ledger.claim_next(self.db, branch="fix/T-1")
        self.run_cmd(
            {"ticket": "T-1", "ok": True, "branch": "fix/T-1"},
            {"ok": False, "reason": "quality_gate_failed",
             "detail": "new_coverage threshold 80 actual 72.5"})
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "escalated")
        self.assertIn("quality_gate_failed", row["note"])
        self.assertIn("new_coverage", row["note"])
        self.assertIn("threshold 80", row["note"])
        self.assertIn("actual 72.5", row["note"])

    def test_threads_max_attempts_to_fix_next(self):
        args = SimpleNamespace(
            db=self.db, repo=str(self.root), tirion_cmd=None, project="",
            base=None, gate_timeout=1, gate_interval=0.1, max_attempts=5)
        with mock.patch.object(cli.fixer, "fix_next", return_value=None) as fix_next:
            outcome = cli._run_one(args)
        self.assertEqual(outcome["outcome"], "idle")
        self.assertEqual(fix_next.call_args.kwargs["max_attempts"], 5)

    def test_rejects_max_attempts_below_one(self):
        args = SimpleNamespace(
            db=self.db, repo=str(self.root), tirion_cmd=None, project="",
            base=None, gate_timeout=1, gate_interval=0.1, max_attempts=0)
        with mock.patch.object(cli.fixer, "fix_next") as fix_next:
            rc, out, err = capture(cli.cmd_run_one, args)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--max-attempts", err)
        self.assertIn("night-medic:", err)
        fix_next.assert_not_called()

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
        self.assertTrue((self.root / "morning-report.html").exists())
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
        self.assertIn(
            "loop stopped (max_tickets): 2 ticket(s) processed, 2 merged", out
        )

    def test_loop_budget_stop_reports_remaining_and_resume_env(self):
        ledger.add_ticket(self.db, "T-2", "second", severity="MAJOR")
        ledger.add_ticket(self.db, "T-3", "third", severity="MINOR")
        ledger.add_cost(self.db, "T-2", 0.20)
        env = {"NM_BUDGET_CNY": "0.60", "NM_TICKET_RESERVE_CNY": "0.50"}
        with mock.patch.dict(os.environ, env):
            rc, out, _ = self.run_loop(
                [{"outcome": "budget_exhausted", "ticket": "T-2"}])
        self.assertEqual(rc, 0)
        self.assertIn("remaining tickets: 2 (T-2, T-3)", out)
        # spend 0.20 + MAJOR reserve 0.50 + MINOR reserve 0.25 = 0.95
        self.assertIn("NM_BUDGET_CNY=0.95", out)
        stop = [e for e in self.log_entries()
                if e["event"] == "loop.budget_stop"][-1]
        self.assertEqual(stop["remaining"], 2)
        self.assertEqual(stop["tickets"], ["T-2", "T-3"])
        self.assertEqual((stop["processed"], stop["merged"]), (0, 0))
        self.assertEqual(stop["resume_budget_cny"], 0.95)

    def test_loop_stops_when_stop_file_exists_before_start(self):
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        stop = self.root / "logs" / "STOP"
        stop.parent.mkdir(parents=True, exist_ok=True)
        stop.write_text("", encoding="utf-8")
        with mock.patch.object(cli, "_recover", return_value=([], "main")), \
                mock.patch.object(cli, "_run_one") as run_one:
            rc, out, _ = capture(cli.cmd_run_loop, self.loop_args())
        self.assertEqual(rc, 0)
        self.assertIn("loop stopped (stop_file): 0 ticket(s) processed", out)
        run_one.assert_not_called()
        self.assertTrue((self.root / "report.md").exists())
        stop_evt = [e for e in self.log_entries() if e["event"] == "loop.stop"][-1]
        self.assertEqual(stop_evt["reason"], "stop_file")

    def test_loop_stop_file_env_override_stops_after_current_ticket(self):
        stop = self.root / "custom" / "halt"
        merged = {"outcome": "merged", "ticket": "T-1", "branch": "fix/T-1"}
        def create_stop(*_a, **_k):
            stop.parent.mkdir(parents=True, exist_ok=True)
            stop.write_text("", encoding="utf-8")
            return merged

        with mock.patch.dict(os.environ, {"NM_STOP_FILE": str(stop)}), \
                mock.patch.object(cli, "_recover", return_value=([], "main")), \
                mock.patch.object(cli, "_run_one", side_effect=create_stop) as run_one:
            rc, out, _ = capture(cli.cmd_run_loop, self.loop_args())
        self.assertEqual(rc, 0)
        self.assertIn("loop stopped (stop_file): 1 ticket(s) processed, 1 merged", out)
        self.assertEqual(run_one.call_count, 1)
        self.assertTrue((self.root / "report.md").exists())

    def test_loop_timeout_before_first_ticket(self):
        # A deadline already in the past must stop without claiming work.
        ticks = iter([1000.0, 1000.0 + 3600.0])

        def fake_monotonic():
            return next(ticks, 1000.0 + 3600.0)

        with mock.patch.object(cli.time, "monotonic",
                               side_effect=fake_monotonic):
            rc, out, _ = self.run_loop([], max_hours=0.5)
        self.assertEqual(rc, 0)
        self.assertIn("loop stopped (timeout): 0 ticket(s)", out)

    def test_loop_rejects_nonsensical_limits(self):
        cases = (
            ({"max_tickets": 0}, "--max-tickets"),
            ({"max_tickets": -3}, "--max-tickets"),
            ({"max_hours": 0.0}, "--max-hours"),
            ({"max_hours": -1.0}, "--max-hours"),
            ({"max_hours": float("nan")}, "--max-hours"),
            ({"max_attempts": 0}, "--max-attempts"),
            ({"max_attempts": -1}, "--max-attempts"),
        )
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                with mock.patch.object(cli, "_recover") as recover, \
                        mock.patch.object(cli, "_run_one") as run_one:
                    rc, out, err = capture(cli.cmd_run_loop,
                                           self.loop_args(**overrides))
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertIn(expected, err)
                self.assertIn("night-medic:", err)
                recover.assert_not_called()
                run_one.assert_not_called()
                self.assertFalse((self.root / "report.md").exists())
                self.assertNotIn("loop.start",
                                 [e["event"] for e in self.log_entries()])

    def test_loop_writes_checkpoint_report_after_elapsed_interval(self):
        # The clock jumps past the default 60-minute interval between tickets;
        # the loop must write a checkpoint report and log processed/merged/spent.
        self.assertEqual(cli._checkpoint_seconds(), 3600)
        ticks = iter([0.0, 0.0, 7200.0, 7200.0, 7200.0, 7200.0])

        def fake_monotonic():
            return next(ticks, 7200.0)

        merged = {"outcome": "merged", "ticket": "T-1", "branch": "fix/T-1"}
        with mock.patch.object(cli.time, "monotonic", side_effect=fake_monotonic):
            rc, _, _ = self.run_loop([merged, merged, {"outcome": "idle"}])
        self.assertEqual(rc, 0)
        entries = self.log_entries()
        events = [e["event"] for e in entries]
        checkpoints = [e for e in entries if e["event"] == "loop.checkpoint"]
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual((checkpoints[0]["processed"], checkpoints[0]["merged"],
                          checkpoints[0]["spent_cny"]), (1, 1, 0.0))
        self.assertEqual(checkpoints[0]["report"], str(self.root / "report.md"))
        self.assertLess(events.index("loop.checkpoint"), events.index("loop.stop"))

    def test_loop_checkpoint_zero_disables_and_env_fails_closed(self):
        ticks = iter([0.0, 0.0, 7200.0, 7200.0, 7200.0, 7200.0])

        def fake_monotonic():
            return next(ticks, 7200.0)

        merged = {"outcome": "merged", "ticket": "T-1", "branch": "fix/T-1"}
        with mock.patch.dict(os.environ, {"NM_CHECKPOINT_MINUTES": "0"}), \
                mock.patch.object(cli.time, "monotonic", side_effect=fake_monotonic):
            rc, _out, _ = self.run_loop([merged, {"outcome": "idle"}])
        self.assertEqual(rc, 0)
        self.assertNotIn("loop.checkpoint",
                         [e["event"] for e in self.log_entries()])
        self.assertEqual(cli._checkpoint_seconds(), 3600)
        for raw in ("lots", "-1", "nan", "inf"):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ,
                                     {"NM_CHECKPOINT_MINUTES": raw}), \
                        mock.patch.object(cli, "_recover") as recover, \
                        mock.patch.object(cli, "_run_one") as run_one:
                    rc, out, err = capture(cli.cmd_run_loop, self.loop_args())
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertIn("NM_CHECKPOINT_MINUTES", err)
                recover.assert_not_called()
                run_one.assert_not_called()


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

    def test_cmd_recover_rejects_nonsensical_max_attempts(self):
        for value in (0, -1):
            with self.subTest(max_attempts=value):
                with mock.patch.object(cli, "_recover") as recover:
                    rc, out, err = capture(cli.cmd_recover,
                                           self.recover_args(max_attempts=value))
                self.assertEqual(rc, 2)
                self.assertEqual(out, "")
                self.assertIn("--max-attempts", err)
                self.assertIn("night-medic:", err)
                recover.assert_not_called()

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

    def test_cmd_recover_suffixes_stash_name_collision_and_prints_both(self):
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 17, 3, 4, 5, tzinfo=timezone.utc)

        name = "night-medic-recovery-20261217T030405Z"
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.git("stash", "push", "-u", "-m", name)
        (self.repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
        with mock.patch.object(cli, "datetime", FrozenDateTime):
            rc, out, err = capture(cli.cmd_recover, self.recover_args())
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn(name, out)
        self.assertIn(f"{name}-2", out)
        stash_list = self.git("stash", "list").stdout
        self.assertIn(name, stash_list)
        self.assertIn(f"{name}-2", stash_list)
        collision = [e for e in self.log_entries()
                     if e["event"] == "resume.stash_collision"][-1]
        self.assertEqual(collision["existing"], name)
        self.assertEqual(collision["stash"], f"{name}-2")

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
        self.assertIsNone(args.min_severity)
        self.assertIsNone(args.types)
        self.assertIsNone(args.branch)
        args = parser.parse_args(["scout", "--branch", "develop"])
        self.assertEqual(args.branch, "develop")
        args = parser.parse_args([
            "scout", "--min-severity", "critical", "--types", "BUG,CODE_SMELL"])
        self.assertEqual(args.min_severity, "CRITICAL")
        self.assertEqual(args.types, "BUG,CODE_SMELL")
        args = parser.parse_args(["recover", "--base", "main"])
        self.assertEqual(args.func, cli.cmd_recover)
        args = parser.parse_args(["report"])
        self.assertEqual(args.out, "reports/morning-report.md")
        self.assertIsNone(args.html)
        args = parser.parse_args(["report", "--html", "r.html"])
        self.assertEqual(args.html, "r.html")
        args = parser.parse_args(["run-one"])
        self.assertEqual(args.func, cli.cmd_run_one)
        self.assertEqual(args.max_attempts, 3)
        args = parser.parse_args(["run-one", "--max-attempts", "5"])
        self.assertEqual(args.max_attempts, 5)
        args = parser.parse_args(["vacuum"])
        self.assertEqual(args.func, cli.cmd_vacuum)

    def test_subcommand_help_includes_example(self):
        for command in (
            "scout", "run-one", "run-loop", "recover", "status", "report"
        ):
            with self.subTest(command=command):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(err), \
                        self.assertRaises(SystemExit) as ctx:
                    cli.main([command, "--help"])
                self.assertEqual(ctx.exception.code, 0)
                self.assertIn(f"Example: night-medic {command}", out.getvalue())

    def test_parser_rejects_unknown_and_missing_command(self):
        parser = cli.build_parser()
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(["bogus"])
            self.assertEqual(ctx.exception.code, 2)
            with self.assertRaises(SystemExit):
                parser.parse_args([])

    def test_main_run_loop_invalid_limits_exit_2(self):
        with mock.patch.object(cli, "_recover") as recover:
            rc, out, err = capture(cli.main, [
                "run-loop", "--db", self.db, "--repo", str(self.root),
                "--max-hours", "-1", "--out", str(self.root / "r.md")])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--max-hours", err)
        recover.assert_not_called()

    def test_retry_failed_cli_limit_and_include_escalated(self):
        ledger.add_ticket(self.db, "T-1", "failed one")
        ledger.add_ticket(self.db, "T-2", "failed two")
        ledger.add_ticket(self.db, "T-3", "escalated")
        ledger.mark_failed(self.db, "T-1", note="boom")
        ledger.mark_failed(self.db, "T-2", note="boom")
        ledger.mark_escalated(self.db, "T-3", note="manual")
        rc, out, err = capture(cli.main, [
            "retry-failed", "--db", self.db, "--limit", "1"])
        self.assertEqual(rc, 0)
        self.assertIn("1 ticket(s) reset to open", out)
        self.assertEqual(err, "")
        self.assertEqual(len(ledger.list_tickets(self.db, status="open")), 1)
        self.assertEqual(len(ledger.list_tickets(self.db, status="failed")), 1)
        self.assertEqual(len(ledger.list_tickets(self.db, status="escalated")), 1)
        rc, out, _ = capture(cli.main, [
            "retry-failed", "--db", self.db, "--include-escalated"])
        self.assertEqual(rc, 0)
        self.assertIn("2 ticket(s) reset to open", out)
        self.assertEqual(ledger.list_tickets(self.db, status="failed"), [])
        self.assertEqual(ledger.list_tickets(self.db, status="escalated"), [])
        self.assertIn("retry.done", [e["event"] for e in self.log_entries()])
        rc, out, err = capture(cli.main, [
            "retry-failed", "--db", self.db, "--limit", "0"])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--limit", err)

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
                               ["night-medic", "status", "--db", self.db]), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                self.assertRaises(SystemExit) as ctx:
            runpy.run_module("night_medic.cli", run_name="__main__")
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("open: 0", out.getvalue())

    def test_package_main_guard(self):
        with mock.patch.object(sys, "argv",
                               ["night-medic", "status", "--db", self.db]), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                self.assertRaises(SystemExit) as ctx:
            runpy.run_module("night_medic", run_name="__main__")
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("open: 0", out.getvalue())


class CliDoctorTests(GitRepoCase):
    def run_doctor(self, *extra):
        return capture(cli.main, [
            "doctor", "--db", self.db, "--repo", str(self.repo), *extra])

    def test_doctor_all_checks_pass_in_git_repo(self):
        with mock.patch.object(cli, "_sonar_project_reachable",
                               return_value=True) as probe:
            rc, out, err = self.run_doctor(
                "--project", "my-project", "--tirion-cmd", sys.executable)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(err, "")
        probe.assert_called_once_with("my-project")
        for name in ("git", "worktree", "db", "budget", "tirion", "sonar"):
            self.assertIn(f"PASS {name}:", out)
        self.assertNotIn("FAIL", out)

    def test_doctor_fails_when_repo_is_not_a_git_worktree(self):
        failure = subprocess.CompletedProcess(
            ["git"], 128, "", "fatal: not a git repository")
        with mock.patch.object(cli.fixer, "git", return_value=failure):
            rc, out, _ = self.run_doctor(
                "--project", "p", "--tirion-cmd", sys.executable)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL worktree:", out)
        self.assertIn("not a git repository", out)

    def test_doctor_worktree_checks_cover_pass_fail_and_git_error(self):
        level, detail = cli._doctor_worktree(str(self.repo))
        self.assertEqual(level, "PASS")
        self.assertIn("is a git worktree", detail)

        not_worktree = subprocess.CompletedProcess(
            ["git"], 0, "false\n", "")
        with mock.patch.object(cli.fixer, "git", return_value=not_worktree):
            level, detail = cli._doctor_worktree(str(self.repo))
        self.assertEqual(level, "FAIL")
        self.assertIn("false", detail)

        empty_detail = subprocess.CompletedProcess(["git"], 1, "  \n", "")
        with mock.patch.object(cli.fixer, "git", return_value=empty_detail):
            level, detail = cli._doctor_worktree(str(self.repo))
        self.assertEqual(level, "FAIL")
        self.assertIn("not a git worktree", detail)

        with mock.patch.object(cli.fixer, "git", side_effect=OSError("no git")):
            level, detail = cli._doctor_worktree(str(self.repo))
        self.assertEqual(level, "FAIL")
        self.assertIn("cannot run git", detail)

    def test_doctor_budget_checks_cover_pass_and_reserve_exceeds_cap(self):
        with mock.patch.object(cli.budget, "cap_cny", return_value=10.0), \
                mock.patch.object(cli.budget, "ticket_reserve_cny",
                                  return_value=2.0):
            level, detail = cli._doctor_budget()
        self.assertEqual(level, "PASS")
        self.assertIn("cap ¥10.00", detail)

        with mock.patch.object(cli.budget, "cap_cny", return_value=1.0), \
                mock.patch.object(cli.budget, "ticket_reserve_cny",
                                  return_value=2.0):
            level, detail = cli._doctor_budget()
        self.assertEqual(level, "FAIL")
        self.assertIn("NM_TICKET_RESERVE_CNY", detail)
        self.assertIn("exceeds NM_BUDGET_CNY", detail)

    def test_doctor_warns_without_project_key_and_skips_network(self):
        with mock.patch.object(cli, "_sonar_project_reachable") as probe:
            rc, out, err = self.run_doctor("--tirion-cmd", sys.executable)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("WARN sonar:", out)
        self.assertNotIn("FAIL", out)
        probe.assert_not_called()

    def test_doctor_fails_on_invalid_budget_env(self):
        with mock.patch.dict(os.environ, {"NM_BUDGET_CNY": "banana"}), \
                mock.patch.object(cli, "_sonar_project_reachable",
                                  return_value=True):
            rc, out, _ = self.run_doctor(
                "--project", "p", "--tirion-cmd", sys.executable)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL budget:", out)
        self.assertIn("NM_BUDGET_CNY", out)

    def test_doctor_fails_when_tirion_command_is_not_on_path(self):
        with mock.patch.object(cli, "_sonar_project_reachable",
                               return_value=True):
            rc, out, _ = self.run_doctor(
                "--project", "p", "--tirion-cmd", "definitely-no-such-tirion")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL tirion:", out)
        self.assertIn("not found on PATH", out)

    def test_doctor_fails_when_db_path_is_a_directory(self):
        args = SimpleNamespace(db=str(self.root), repo=str(self.repo),
                               project="p", tirion_cmd=sys.executable)
        with mock.patch.object(cli, "_sonar_project_reachable",
                               return_value=True):
            rc, out, _ = capture(cli.cmd_doctor, args)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL db:", out)

    def test_doctor_reports_unreachable_sonar_as_fail(self):
        with mock.patch.object(cli, "_sonar_project_reachable",
                               side_effect=urllib.error.URLError("timed out")):
            rc, out, _ = self.run_doctor(
                "--project", "p", "--tirion-cmd", sys.executable)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL sonar:", out)
        self.assertIn("timed out", out)

    def test_doctor_warns_when_sonar_requires_token(self):
        error = urllib.error.HTTPError(
            "https://sonarcloud.io/api/qualitygates/project_status",
            401, "Unauthorized", {}, None)
        with mock.patch.object(cli, "_sonar_project_reachable", side_effect=error):
            rc, out, err = self.run_doctor(
                "--project", "p", "--tirion-cmd", sys.executable)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("WARN sonar:", out)
        self.assertNotIn("FAIL", out)

    def test_sonar_probe_is_tokenless_and_uses_short_timeout(self):
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["request"] = request
            captured["timeout"] = timeout
            return FakeResponse(b'{"projectStatus": {"status": "OK"}}')

        with mock.patch.object(cli.urllib.request, "urlopen",
                               side_effect=fake_urlopen):
            self.assertTrue(cli._sonar_project_reachable("my-project"))
        request = captured["request"]
        self.assertIsNone(request.get_header("Authorization"))
        self.assertLessEqual(captured["timeout"], cli.SONAR_PROBE_TIMEOUT)
        self.assertIn("projectKey=my-project", request.full_url)

    def test_sonar_probe_rejects_non_http_base_url(self):
        with mock.patch.object(cli.urllib.request, "urlopen") as open_mock, \
                self.assertRaises(ValueError):
            cli._sonar_project_reachable(
                "my-project", base_url="file:///etc/passwd")
        open_mock.assert_not_called()


class GatekeeperEdgeTests(GitRepoCase):
    def test_quality_gate_status_without_token_queries_public_api(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            payload = {"projectStatus": {"status": "OK"}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(gatekeeper.urllib.request, "urlopen", fake_urlopen):
            self.assertEqual(gatekeeper.quality_gate_status("proj", token=""), "OK")
        self.assertEqual(len(requests), 1)
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(requests[0].full_url).query)
        self.assertEqual(query["projectKey"], ["proj"])
        self.assertNotIn("Authorization", requests[0].headers)
        self.assertEqual(gatekeeper.quality_gate_status("", token=""), "NONE")
        self.assertFalse(gatekeeper.gate_configured(token=""))
        self.assertTrue(gatekeeper.gate_configured(token="sekret"))  # noqa: S106 - test token

    def test_parse_gate_status_handles_malformed_payloads(self):
        self.assertEqual(gatekeeper._parse_gate_status("not-a-dict"), ("UNKNOWN", ()))
        self.assertEqual(
            gatekeeper._parse_gate_status({"projectStatus": ["bad"]}),
            ("UNKNOWN", ()))
        self.assertEqual(
            gatekeeper._parse_gate_status(
                {"projectStatus": {"status": "ERROR", "conditions": ["bad"]}}),
            ("ERROR", ()))

    def test_sonar_queries_reject_non_http_base_url(self):
        with mock.patch.object(gatekeeper.urllib.request, "urlopen") as open_mock:
            with self.assertRaises(ValueError):
                gatekeeper.quality_gate_status(
                    "proj", token="", base_url="file:///etc/passwd")
            with self.assertRaises(ValueError):
                gatekeeper.sonar_measures(
                    "proj", base_url="file:///etc/passwd")
        open_mock.assert_not_called()

    def test_sonar_measures_empty_project_key_returns_empty(self):
        with mock.patch.object(gatekeeper.urllib.request, "urlopen") as open_mock:
            self.assertEqual(gatekeeper.sonar_measures(""), {})
        open_mock.assert_not_called()

    def test_quality_gate_ok_tokenless_ok_and_fail_closed_statuses(self):
        with mock.patch.object(
            gatekeeper, "quality_gate_status", return_value="OK"
        ) as status:
            self.assertTrue(gatekeeper.quality_gate_ok(project_key="proj", token=""))
        status.assert_called_once_with("proj", token="",
                                       base_url=gatekeeper.DEFAULT_BASE_URL)
        for value in ("NONE", "UNKNOWN", "ERROR"):
            with mock.patch.object(
                gatekeeper, "quality_gate_status", return_value=value
            ):
                self.assertFalse(gatekeeper.quality_gate_ok(
                    project_key="proj", token="", timeout=0))

    def test_quality_gate_ok_branch_forwards_branch_to_status_query(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            payload = {"projectStatus": {"status": "OK"}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(gatekeeper.urllib.request, "urlopen", fake_urlopen):
            self.assertTrue(gatekeeper.quality_gate_ok(
                project_key="proj", token="", branch="fix/T-1", timeout=0))
        self.assertEqual(len(requests), 1)
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(requests[0].full_url).query)
        self.assertEqual(query["branch"], ["fix/T-1"])

    def test_quality_gate_ok_tokenless_network_error_blocks(self):
        with mock.patch.object(gatekeeper.urllib.request, "urlopen",
                               side_effect=urllib.error.URLError("offline")), \
                mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")):
            with self.assertRaises(urllib.error.URLError):
                gatekeeper.quality_gate_ok(project_key="proj", token="", timeout=0)
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1", project_key="proj")
        self.assertEqual(result["reason"], "gate_error")

    def test_gate_and_merge_tokenless_ok_merges(self):
        def fake_urlopen(request, timeout=None):
            payload = {"projectStatus": {"status": "OK"}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper.urllib.request, "urlopen", fake_urlopen), \
                mock.patch.object(gatekeeper, "merge_to_main",
                                  return_value=(True, "merged ok")):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1", project_key="proj", gate_timeout=0)
        self.assertEqual(result, {"ok": True, "reason": "merged",
                                  "detail": "merged ok"})

    def test_gate_and_merge_records_sonar_measures_in_gate_green(self):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            if "project_status" in request.full_url:
                payload = {"projectStatus": {"status": "OK"}}
            else:
                payload = {"component": {"measures": [
                    {"metric": "coverage", "value": "82.5"},
                    {"metric": "bugs", "value": "1"},
                    {"metric": "vulnerabilities", "value": "0"},
                    {"metric": "code_smells", "value": "7"},
                ]}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        events = []

        def log(event, **fields):
            events.append({"event": event, **fields})

        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper.urllib.request, "urlopen", fake_urlopen), \
                mock.patch.object(gatekeeper, "merge_to_main",
                                  return_value=(True, "merged ok")):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1", project_key="proj",
                gate_timeout=0, log=log)
        self.assertTrue(result["ok"])
        measures_request = [
            r for r in requests if "api/measures/component" in r.full_url
        ]
        self.assertEqual(len(measures_request), 1)
        self.assertNotIn("Authorization", measures_request[0].headers)
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(measures_request[0].full_url).query)
        self.assertEqual(query["component"], ["proj"])
        self.assertEqual(query["metricKeys"],
                         ["coverage,bugs,vulnerabilities,code_smells"])
        green = [e for e in events if e["event"] == "gate.green"]
        self.assertEqual(len(green), 1)
        self.assertEqual(green[0]["coverage"], "82.5")
        self.assertEqual(green[0]["bugs"], "1")
        self.assertEqual(green[0]["vulnerabilities"], "0")
        self.assertEqual(green[0]["code_smells"], "7")
        self.assertEqual(green[0]["measures"], {
            "coverage": "82.5", "bugs": "1",
            "vulnerabilities": "0", "code_smells": "7",
        })

    def test_gate_and_merge_measures_failure_warns_without_blocking(self):
        def fake_urlopen(request, timeout=None):
            if "project_status" in request.full_url:
                payload = {"projectStatus": {"status": "OK"}}
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            raise urllib.error.URLError("measures down")

        events = []

        def log(event, **fields):
            events.append({"event": event, **fields})

        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper.urllib.request, "urlopen", fake_urlopen), \
                mock.patch.object(gatekeeper, "merge_to_main",
                                  return_value=(True, "merged ok")):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1", project_key="proj",
                gate_timeout=0, log=log)
        self.assertEqual(result, {"ok": True, "reason": "merged",
                                  "detail": "merged ok"})
        warnings = [e for e in events
                    if e["event"] == "gate.sonar_measures_warning"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("measures down", warnings[0]["detail"])
        self.assertTrue(any(e["event"] == "gate.green" for e in events))

    def test_gate_and_merge_tokenless_failure_reason(self):
        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "quality_gate_ok", return_value=False):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1", project_key="proj")
        self.assertEqual(result["reason"], "quality_gate_failed")

    def test_gate_and_merge_error_status_includes_failing_condition(self):
        def fake_urlopen(request, timeout=None):
            payload = {"projectStatus": {"status": "ERROR", "conditions": [
                {"metricKey": "new_coverage", "status": "ERROR",
                 "errorThreshold": "80", "actualValue": "72.5"},
                {"metricKey": "bugs", "status": "OK",
                 "errorThreshold": "0", "actualValue": "0"},
            ]}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        events = []

        def log(event, **fields):
            events.append({"event": event, **fields})

        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper.urllib.request, "urlopen", fake_urlopen):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1", project_key="proj",
                gate_timeout=0, log=log)
        self.assertEqual(result["reason"], "quality_gate_failed")
        self.assertEqual(result["conditions"], [
            {"metric": "new_coverage", "threshold": "80", "actual": "72.5"}
        ])
        self.assertIn("new_coverage", result["detail"])
        self.assertIn("80", result["detail"])
        self.assertIn("72.5", result["detail"])
        blocked = [e for e in events if e["event"] == "gate.blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason"], "quality_gate_failed")
        self.assertEqual(blocked[0]["metric"], "new_coverage")
        self.assertEqual(blocked[0]["threshold"], "80")
        self.assertEqual(blocked[0]["actual"], "72.5")
        self.assertIn("new_coverage", blocked[0]["condition"])
        self.assertEqual(blocked[0]["conditions"], result["conditions"])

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
                    "my proj", token="sekret",  # noqa: S106 - test token
                    base_url="https://example.invalid/"),
                "OK")
            self.assertEqual(
                gatekeeper.quality_gate_status("proj", token="sekret"),  # noqa: S106 - test token
                "UNKNOWN")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(requests[0].full_url).query)
        self.assertEqual(query["projectKey"], ["my proj"])
        self.assertEqual(requests[0].headers.get("Authorization"), "Bearer sekret")

    @staticmethod
    def _http_error(code):
        return urllib.error.HTTPError(
            "https://sonarcloud.io/invalid", code, "boom", {}, None)

    def test_quality_gate_status_retries_transient_urlerror(self):
        calls = []
        sleeps = []

        def flaky_urlopen(request, timeout=None):
            calls.append(request)
            if len(calls) < 3:
                raise urllib.error.URLError("transient")
            payload = {"projectStatus": {"status": "OK"}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(gatekeeper.urllib.request, "urlopen", flaky_urlopen):
            status = gatekeeper.quality_gate_status(
                "proj", token="", sleep=sleeps.append)
        self.assertEqual(status, "OK")
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.25, 0.5])

    def test_quality_gate_status_retries_429_and_5xx(self):
        for code in (429, 503):
            calls = []
            sleeps = []

            def flaky_urlopen(request, timeout=None, code=code,
                              calls=calls, sleeps=sleeps):
                calls.append(request)
                if len(calls) == 1:
                    raise self._http_error(code)
                payload = {"projectStatus": {"status": "OK"}}
                return FakeResponse(json.dumps(payload).encode("utf-8"))

            with mock.patch.object(gatekeeper.urllib.request, "urlopen",
                                   flaky_urlopen):
                status = gatekeeper.quality_gate_status(
                    "proj", token="", sleep=sleeps.append)
            self.assertEqual(status, "OK")
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(sleeps), 1)

    def test_quality_gate_status_4xx_other_than_429_fails_immediately(self):
        calls = []
        sleeps = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            raise self._http_error(404)

        with mock.patch.object(gatekeeper.urllib.request, "urlopen",
                               fake_urlopen), \
                self.assertRaises(urllib.error.HTTPError):
            gatekeeper.quality_gate_status(
                "proj", token="", sleep=sleeps.append)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

    def test_quality_gate_status_gives_up_after_three_attempts(self):
        calls = []
        sleeps = []

        def always_down(request, timeout=None):
            calls.append(request)
            raise urllib.error.URLError("offline")

        with mock.patch.object(gatekeeper.urllib.request, "urlopen",
                               always_down), \
                self.assertRaises(urllib.error.URLError):
            gatekeeper.quality_gate_status(
                "proj", token="", sleep=sleeps.append)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.25, 0.5])

    def test_quality_gate_status_retries_incomplete_read(self):
        # 2026-12-21: six finished fixes escalated on one IncompleteRead
        # because only URLError was retried.
        calls = []

        def flaky_urlopen(request, timeout=None):
            calls.append(request)
            if len(calls) == 1:
                raise http.client.IncompleteRead(b"x" * 931)
            if len(calls) == 2:
                raise ConnectionResetError("remote end closed")
            payload = {"projectStatus": {"status": "OK"}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(gatekeeper.urllib.request, "urlopen",
                               flaky_urlopen):
            status = gatekeeper.quality_gate_status(
                "proj", token="", sleep=lambda _s: None)
        self.assertEqual(status, "OK")
        self.assertEqual(len(calls), 3)

    def test_gate_and_merge_survives_transient_sonar_error(self):
        calls = []

        def flaky_urlopen(request, timeout=None):
            calls.append(request)
            if len(calls) == 1:
                raise urllib.error.URLError("transient")
            payload = {"projectStatus": {"status": "OK"}}
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(gatekeeper.urllib.request, "urlopen", flaky_urlopen), \
                mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "merge_to_main",
                                  return_value=(True, "merged ok")):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1", project_key="proj", gate_timeout=0)
        self.assertEqual(result, {"ok": True, "reason": "merged",
                                  "detail": "merged ok"})
        self.assertEqual(len(calls), 2)

    def test_quality_gate_ok_ok_error_and_missing_project(self):
        with mock.patch.object(gatekeeper, "quality_gate_status", return_value="OK"):
            self.assertTrue(gatekeeper.quality_gate_ok(
                project_key="proj", token="sekret"))  # noqa: S106 - test token
        with mock.patch.object(gatekeeper, "quality_gate_status", return_value="ERROR"):
            self.assertFalse(gatekeeper.quality_gate_ok(
                project_key="proj", token="sekret"))  # noqa: S106 - test token
        with self.assertRaises(ValueError):
            gatekeeper.quality_gate_ok(project_key="", token="sekret")  # noqa: S106 - test token
        with mock.patch.dict(os.environ, {"SONAR_PROJECT_KEY": "env-proj"}), \
                mock.patch.object(gatekeeper, "quality_gate_status",
                                  return_value="OK") as status:
            self.assertTrue(gatekeeper.quality_gate_ok(token="sekret"))  # noqa: S106 - test token
        status.assert_called_once_with("env-proj", token="sekret",  # noqa: S106 - test token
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
            SimpleNamespace(returncode=0, stdout="app.py\n", stderr=""),  # diff -U
            SimpleNamespace(returncode=1, stdout="", stderr="no merge"),  # abort
        ]
        with mock.patch.object(gatekeeper, "git", side_effect=results):
            ok, detail = gatekeeper.merge_to_main(
                str(self.repo), "fix/T-1", base_branch="main")
        self.assertFalse(ok)
        self.assertIn("merge --abort also failed: no merge", detail)
        self.assertIn("conflicted files: app.py", detail)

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

    def test_gate_and_merge_skip_tests_env_skips_duplicate_run_but_keeps_gate(self):
        events = []
        log = lambda event, **fields: events.append(event)  # noqa: E731
        with mock.patch.dict(os.environ, {"NM_SKIP_GATE_TESTS": "1"}), \
                mock.patch.object(gatekeeper, "run_tests") as run_tests, \
                mock.patch.object(gatekeeper, "quality_gate_ok", return_value=False), \
                mock.patch.object(gatekeeper, "gate_configured", return_value=True):
            result = gatekeeper.gate_and_merge(str(self.repo), "fix/T-1", log=log)
        run_tests.assert_not_called()
        self.assertEqual(result["reason"], "quality_gate_failed")
        self.assertEqual(events, ["gate.tests_passed", "gate.blocked"])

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

    def test_gate_and_merge_refuses_when_branch_not_ahead_of_base(self):
        self.git("branch", "fix/T-1")
        events = []
        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "quality_gate_ok", return_value=True), \
                mock.patch.object(gatekeeper, "merge_to_main") as merge:
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1",
                log=lambda event, **fields: events.append((event, fields)))
        self.assertEqual(result, {"ok": False, "reason": "no_commits"})
        merge.assert_not_called()
        self.assertIn(("gate.blocked", {"branch": "fix/T-1",
                                        "reason": "no_commits"}), events)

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

    def test_gate_and_merge_deletes_branch_after_merge(self):
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.git("commit", "-am", "fix")
        self.git("checkout", "main")
        events = []
        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "quality_gate_ok", return_value=True):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1",
                log=lambda event, **fields: events.append((event, fields)))
        self.assertEqual(result["reason"], "merged")
        self.assertIn("gate.branch_deleted", [event for event, _fields in events])
        ref = self.git(
            "show-ref", "--verify", "--quiet", "refs/heads/fix/T-1", check=False
        )
        self.assertNotEqual(ref.returncode, 0)

    def test_gate_and_merge_keeps_branch_when_merge_fails(self):
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.git("commit", "-am", "fix")
        self.git("checkout", "main")
        events = []
        with mock.patch.object(gatekeeper, "run_tests", return_value=(0, "ok")), \
                mock.patch.object(gatekeeper, "quality_gate_ok", return_value=True), \
                mock.patch.object(gatekeeper, "merge_to_main",
                                  return_value=(False, "conflict")):
            result = gatekeeper.gate_and_merge(
                str(self.repo), "fix/T-1",
                log=lambda event, **fields: events.append((event, fields)))
        self.assertEqual(result["reason"], "merge_failed")
        self.assertNotIn("gate.branch_deleted", [event for event, _fields in events])
        ref = self.git(
            "show-ref", "--verify", "--quiet", "refs/heads/fix/T-1", check=False
        )
        self.assertEqual(ref.returncode, 0)

    def test_every_function_is_fully_type_annotated(self):
        functions = [
            obj for name, obj in inspect.getmembers(gatekeeper, inspect.isfunction)
            if obj.__module__ == gatekeeper.__name__
        ]
        self.assertTrue(functions)
        for func in functions:
            with self.subTest(func=func.__qualname__):
                hints = typing.get_type_hints(func)
                self.assertIn("return", hints)
                self.assertIsNot(hints["return"], typing.Any)
                for param in inspect.signature(func).parameters.values():
                    if param.name in ("self", "cls"):
                        continue
                    self.assertIn(param.name, hints)
                    self.assertIsNot(param.annotation, inspect.Parameter.empty)

    def test_every_nested_function_is_type_annotated(self):
        tree = ast.parse(Path(gatekeeper.__file__).read_text(encoding="utf-8"))
        defs = [node for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.assertTrue(defs)
        for node in defs:
            with self.subTest(func=node.name):
                self.assertIsNotNone(node.returns)
                for arg in (*node.args.posonlyargs, *node.args.args,
                            *node.args.kwonlyargs):
                    if arg.arg in ("self", "cls"):
                        continue
                    self.assertIsNotNone(arg.annotation)
                if node.args.vararg is not None:
                    self.assertIsNotNone(node.args.vararg.annotation)
                if node.args.kwarg is not None:
                    self.assertIsNotNone(node.args.kwarg.annotation)


class FixerEdgeTests(GitRepoCase):
    def setUp(self):
        super().setUp()
        log_patcher = mock.patch.dict(
            os.environ, {"NM_LOG_PATH": str(self.root / "logs" / "run.jsonl")}
        )
        log_patcher.start()
        self.addCleanup(log_patcher.stop)
        ledger.add_ticket(self.db, "T-1", "smell", file="app.py", line=1,
                          message="Commit subject has no context", rule="backlog/agent")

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

    def test_build_prompt_includes_constraints_and_acceptance(self):
        prompt = fixer.build_prompt({"id": "T-10", "title": "smell"})
        self.assertIn("smallest safe change", prompt)
        self.assertIn("do not weaken", prompt.lower())
        self.assertIn("logs/", prompt)
        self.assertIn("*.db", prompt)
        self.assertIn("reports/", prompt)
        self.assertIn("do not modify .github/", prompt.lower())
        self.assertIn("sonar config", prompt.lower())
        self.assertIn("sonar-project.properties", prompt)
        self.assertIn("do not run git commit", prompt.lower())
        self.assertIn("python3 -m unittest discover -s tests -p 'test_*.py'", prompt)
        self.assertIn("Acceptance criteria:", prompt)

    def test_build_prompt_matches_golden_template_output(self):
        ticket = {
            "id": "T-1",
            "title": "smell",
            "file": "app.py",
            "line": 7,
            "rule": "backlog/agent",
            "message": "Commit subject has no context",
        }
        expected = (
            "Fix the following SonarQube issue in this repository. Make the smallest "
            "safe change, keep the tests passing, and do not run git commit "
            "(Night Medic commits for you).\n\n"
            "Ticket: T-1\n"
            "Title: smell\n"
            "Location: app.py:7\n"
            "Rule: backlog/agent\n"
            "Message: Commit subject has no context\n\n"
            "Constraints:\n"
            "- Keep the change minimal and safe; do not refactor unrelated code.\n"
            "- Do not weaken, delete or skip existing tests; add or adjust tests "
            "to prove the fix.\n"
            "- Do not touch logs/, *.db files or reports/.\n"
            "- Do not modify .github/ CI configuration or Sonar config "
            "(sonar-project.properties).\n"
            "- Do not run git commit; Night Medic commits for you.\n\n"
            "Acceptance criteria:\n"
            "- The reported issue is fixed with the smallest safe change.\n"
            "- Unit tests prove the change and no existing test is weakened.\n"
            "- The full test suite passes: "
            "python3 -m unittest discover -s tests -p 'test_*.py'\n"
        )
        self.assertEqual(
            fixer.build_prompt(ticket, recent_commits=[]), expected)
        self.assertEqual(fixer.FIX_PROMPT_TEMPLATE.format(
            id="T-1", title="smell", location="app.py:7",
            rule="backlog/agent", message="Commit subject has no context",
        ), expected)

    def test_build_prompt_appends_last_five_base_commits(self):
        for index in range(1, 7):
            (self.repo / "app.py").write_text(
                f"VALUE = {index + 1}\n", encoding="utf-8")
            self.git("commit", "-am", f"context commit {index}")
        self.git("checkout", "-b", "fix/T-1")
        (self.repo / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
        self.git("commit", "-am", "more context")
        prompt = fixer.build_prompt(
            {"id": "T-11", "title": "smell"},
            repo_dir=self.repo, base="main")
        self.assertIn("Recent commits on the base branch:", prompt)
        for index in (2, 3, 4, 5, 6):
            self.assertIn(f"- context commit {index}", prompt)
        self.assertNotIn("- context commit 1\n", prompt)
        self.assertNotIn("- initial", prompt)
        self.assertNotIn("- more context", prompt)

    def test_build_prompt_git_log_failure_is_best_effort(self):
        ticket = {"id": "T-12", "title": "smell"}
        for outcome in (
            SimpleNamespace(returncode=128, stdout="", stderr="fatal"),
            OSError("git unavailable"),
        ):
            if isinstance(outcome, Exception):
                patcher = mock.patch.object(fixer, "git", side_effect=outcome)
            else:
                patcher = mock.patch.object(fixer, "git", return_value=outcome)
            with patcher:
                prompt = fixer.build_prompt(ticket, repo_dir=self.repo)
            self.assertIn("Ticket: T-12", prompt)
            self.assertNotIn("Recent commits on the base branch:", prompt)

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

    def test_run_tests_restores_skip_gate_tests_env(self):
        proc = SimpleNamespace(returncode=0, stdout="ok\n", stderr="")
        seen = []

        def fake_run(*args, **kwargs):
            seen.append(os.environ.get("NM_SKIP_GATE_TESTS"))
            return proc

        with mock.patch.dict(os.environ, {"NM_SKIP_GATE_TESTS": "1"}), \
                mock.patch.object(fixer.importlib.util, "find_spec",
                                  return_value=object()), \
                mock.patch.object(fixer, "run", side_effect=fake_run):
            self.assertEqual(fixer.run_tests(self.repo), (0, "ok"))
            self.assertEqual(os.environ.get("NM_SKIP_GATE_TESTS"), "1")
        self.assertEqual(seen, [None])

    def test_recent_commit_subjects_nonzero_log_returns_empty(self):
        proc = SimpleNamespace(returncode=128, stdout="", stderr="fatal")
        with mock.patch.object(fixer, "git", return_value=proc):
            self.assertEqual(
                fixer._recent_commit_subjects(self.repo, base="main"), [])

    def test_run_tests_skips_node_modules_and_vendor_trees(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "test_ok.py").write_text(
                "import unittest\n\n\n"
                "class OkTests(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            for name in ("node_modules", "vendor", ".venv", "venv", "__pycache__",
                         "dist", "build", "omega-agent", ".hidden"):
                nested = root / name / "sub"
                nested.mkdir(parents=True)
                (nested / "test_x.py").write_text(
                    "raise RuntimeError('vendor test must not run')\n",
                    encoding="utf-8",
                )
            (root / "pkg" / "node_modules").mkdir(parents=True)
            (root / "pkg" / "node_modules" / "test_x.py").write_text(
                "raise RuntimeError('nested vendor test must not run')\n",
                encoding="utf-8",
            )
            with mock.patch.object(fixer.importlib.util, "find_spec",
                                   return_value=None):
                code, output = fixer.run_tests(root)
        self.assertEqual(code, 0, output)
        self.assertNotIn("node_modules", output)
        self.assertNotIn("vendor", output)
        self.assertNotIn("omega-agent", output)

    def test_test_timeout_env_parsing_and_fail_closed(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NM_TEST_TIMEOUT_SECONDS", None)
            self.assertEqual(fixer.test_timeout_seconds(), 600.0)
        with mock.patch.dict(os.environ, {"NM_TEST_TIMEOUT_SECONDS": "12.5"}):
            self.assertEqual(fixer.test_timeout_seconds(), 12.5)
        for raw in ("lots", "-1", "0", "nan", "inf"):
            with mock.patch.dict(os.environ,
                                 {"NM_TEST_TIMEOUT_SECONDS": raw}), \
                    self.assertRaises(ValueError, msg=raw):
                fixer.test_timeout_seconds()
        proc = SimpleNamespace(returncode=0, stdout="ok\n", stderr="")
        with mock.patch.object(fixer.importlib.util, "find_spec",
                               return_value=object()), \
                mock.patch.object(fixer, "run", return_value=proc) as run, \
                mock.patch.dict(os.environ, {"NM_TEST_TIMEOUT_SECONDS": "12.5"}):
            fixer.run_tests(self.repo)
        self.assertEqual(run.call_args.kwargs["timeout"], 12.5)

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

    def test_fix_next_passes_max_attempts_to_claim_next(self):
        with mock.patch.object(fixer.ledger, "claim_next",
                               return_value=None) as claim_next:
            result = fixer.fix_next(self.db, repo_dir=self.repo,
                                    tirion_cmd="true", max_attempts=5)
        self.assertIsNone(result)
        self.assertEqual(claim_next.call_args.kwargs["max_attempts"], 5)

    def test_fix_next_idle_queue(self):
        empty_db = str(self.root / "empty.db")
        events = []
        result = fixer.fix_next(empty_db, repo_dir=self.repo,
                                log=lambda e, **f: events.append(e))
        self.assertIsNone(result)
        self.assertEqual(events, ["fixer.idle"])

    def test_fix_commit_message_includes_body_context(self):
        agent = self.write_agent(
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n")
        result = self.fix(agent)
        self.assertTrue(result["ok"], result)
        message = self.git("log", "-1", "--format=%B").stdout
        self.assertTrue(message.startswith("fix: smell (T-1)"), message)
        self.assertIn("Ticket: T-1", message)
        self.assertIn("Rule: backlog/agent", message)
        self.assertIn("Location: app.py:1", message)
        self.assertIn("Message: Commit subject has no context", message)

    def test_commit_message_wraps_and_truncates_issue(self):
        subject, body = fixer._commit_message({
            "id": "T-2", "title": "long", "file": "a.py", "line": 7,
            "rule": "r", "message": "word " * 200,
        })
        self.assertEqual(subject, "fix: long (T-2)")
        self.assertIn("Message: ", body)
        self.assertTrue(body.splitlines()[-1].endswith("..."))
        self.assertTrue(all(len(line) <= 72 for line in body.splitlines()))

    def test_fix_next_agent_switching_branch_fails_and_restores_base(self):
        agent = self.write_agent(
            "import subprocess\n"
            "subprocess.run(['git', 'checkout', 'main'], check=True)\n"
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed on main\\n')\n")
        result = self.fix(agent)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "branch_switched")
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        self.assertEqual(self.git("status", "--porcelain").stdout.strip(), "")
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "failed")

    def test_fix_next_fresh_branch_success(self):
        agent = self.write_agent(
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n")
        result = self.fix(agent)
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "fix/T-1")
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["status"], "claimed")
        self.assertEqual(row["actual_cost_cny"], 0)

    def test_fix_next_records_agent_reported_actual_cost(self):
        agent = self.write_agent(
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n"
            "print('some agent chatter')\n"
            "print('NM_COST_CNY=0.125')\n")
        result = self.fix(agent)
        self.assertTrue(result["ok"], result)
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual(row["cost_cny"], 0.50)
        self.assertAlmostEqual(row["actual_cost_cny"], 0.125)
        self.assertAlmostEqual(ledger.total_actual_cost(self.db), 0.125)

    def test_fix_next_records_cost_from_stderr(self):
        # Tirion prints its fee summary to stderr, not stdout.
        agent = self.write_agent(
            "import sys\n"
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n"
            "print('tirion: completed in 1m 17s, 118345 input and 1490 "
            "output tokens, $0.01', file=sys.stderr)\n")
        result = self.fix(agent)
        self.assertTrue(result["ok"], result)
        row = ledger.list_tickets(self.db)[0]
        self.assertAlmostEqual(row["actual_cost_cny"], 0.072)

    def test_fix_next_emits_event_when_actual_cost_unknown(self):
        agent = self.write_agent(
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n")
        events = []
        result = self.fix(agent, log=lambda e, **f: events.append((e, f)))
        self.assertTrue(result["ok"], result)
        unknown = [fields for event, fields in events
                   if event == "fixer.actual_cost_unknown"]
        self.assertEqual(unknown, [{"ticket": "T-1"}])
        self.assertEqual(ledger.list_tickets(self.db)[0]["actual_cost_cny"], 0)

    def test_parse_agent_cost_prefers_tirion_summary(self):
        text = "budget $5 discussed\ntokens, $0.02\n"
        self.assertAlmostEqual(fixer.parse_agent_cost(text), 0.144)

    def test_parse_agent_cost_empty_stdout_is_none(self):
        self.assertIsNone(fixer.parse_agent_cost(""))
        self.assertIsNone(fixer.parse_agent_cost(None))

    def test_truncate_middle_cap_smaller_than_marker(self):
        self.assertEqual(fixer._truncate_middle(b"abcdefghij", 4), b"abcd")

    def test_persist_agent_log_oserror_reports_failure(self):
        path = self.root / "logs" / "agent-T-1.log"
        events = []
        with mock.patch.object(fixer, "_agent_log_path", return_value=path), \
                mock.patch.object(Path, "write_bytes",
                                  side_effect=OSError("disk full")):
            result = fixer._persist_agent_log(
                "T-1", "out", "err",
                lambda event, **fields: events.append((event, fields)))
        self.assertIsNone(result)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "fixer.agent_log_failed")
        self.assertEqual(events[0][1]["path"], str(path))
        self.assertIn("disk full", events[0][1]["detail"])

    def test_tests_only_allowed_for_coverage_ticket(self):
        self.assertTrue(fixer._tests_only_allowed(
            {"title": "Cover uncovered lines in night_medic/cli.py",
             "file": "night_medic/cli.py", "rule": "coverage/uncovered"}))
        self.assertTrue(fixer._tests_only_allowed(
            {"title": "Document public functions in sample_target/test_calc.py",
             "file": "sample_target/test_calc.py", "rule": "findings/auto"}))
        self.assertFalse(fixer._tests_only_allowed(
            {"title": "Fix null deref", "file": "app.py",
             "rule": "python:S2259"}))

    def test_fix_next_ignores_invalid_cost_marker(self):
        agent = self.write_agent(
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n"
            "print('NM_COST_CNY=not-a-number')\n"
            "print('NM_COST_CNY=-1')\n")
        result = self.fix(agent)
        self.assertTrue(result["ok"], result)
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual((row["cost_cny"], row["actual_cost_cny"]), (0.50, 0))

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
            "             '    def test_bad(self):\\n"
            "        self.assertTrue(False)\\n')\n",
            name="breaker.py")
        result = self.fix(breaker)
        self.assertEqual(result["reason"], "tests_failed")

    def test_fix_next_dirty_tree_fails_without_charging(self):
        (self.repo / "app.py").write_text("VALUE = 2  # dirty\n", encoding="utf-8")
        (self.repo / "notes.txt").write_text("untracked\n", encoding="utf-8")
        marker = self.root / "agent_ran"
        agent = self.write_agent(
            f"from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n")
        result = self.fix(agent)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["reason"], "dirty_tree")
        self.assertIsNone(result["ticket"])
        self.assertFalse(marker.exists())
        row = ledger.list_tickets(self.db)[0]
        # Dirty tree must not burn a ticket: queue stays untouched so a
        # crash-leftover tree cannot fail the whole pool round by round.
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["cost_cny"], 0)
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"),
                         "VALUE = 2  # dirty\n")
        self.assertEqual((self.repo / "notes.txt").read_text(encoding="utf-8"),
                         "untracked\n")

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

    def test_fix_next_tests_only_change_fails(self):
        agent = self.write_agent(
            "from pathlib import Path\n"
            "Path('tests').mkdir(exist_ok=True)\n"
            "Path('tests/test_new.py').write_text("
            "'import unittest\\n\\n\\nclass T(unittest.TestCase):\\n'"
            "    '    def test_ok(self):\\n        self.assertTrue(True)\\n', "
            "encoding='utf-8')\n")
        events = []
        result = self.fix(agent, log=lambda e, **f: events.append((e, f)))
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["reason"], "tests_only_change")
        self.assertEqual(ledger.list_tickets(self.db)[0]["status"], "failed")
        self.assertEqual(
            self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        self.assertIn("fixer.failed", [event for event, _ in events])

    def test_fix_next_source_and_tests_logs_tests_touched(self):
        agent = self.write_agent(
            "from pathlib import Path\n"
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n"
            "Path('tests').mkdir(exist_ok=True)\n"
            "Path('tests/test_new.py').write_text("
            "'import unittest\\n\\n\\nclass T(unittest.TestCase):\\n'"
            "    '    def test_ok(self):\\n        self.assertTrue(True)\\n', "
            "encoding='utf-8')\n")
        events = []
        result = self.fix(agent, log=lambda e, **f: events.append((e, f)))
        self.assertTrue(result["ok"], result)
        touched = [fields for event, fields in events
                   if event == "fixer.tests_touched"]
        self.assertEqual(len(touched), 1)
        self.assertEqual(touched[0]["ticket"], "T-1")
        self.assertEqual(touched[0]["files"], ["tests/test_new.py"])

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

        with mock.patch.object(fixer.ledger, "renew_lease",
                               side_effect=flaky_renew), \
                fixer._Heartbeat(self.db, "T-1", 900, 0.005):
            deadline = time.time() + 2
            while len(calls) < 2 and time.time() < deadline:
                time.sleep(0.01)
        self.assertGreaterEqual(len(calls), 2)

    def test_heartbeat_counts_failures_calls_on_error_and_resets(self):
        attempts = []
        errors = []

        def renew(db, ticket_id, lease):
            attempts.append(ticket_id)
            if len(attempts) <= 2:
                raise RuntimeError(f"db busy {len(attempts)}")
            return True

        def on_error(exc, consecutive):
            errors.append((str(exc), consecutive))

        with mock.patch.object(fixer.ledger, "renew_lease", side_effect=renew):
            beat = fixer._Heartbeat(self.db, "T-1", 900, 0.005,
                                    on_error=on_error)
            with beat:
                deadline = time.time() + 2
                while (len(attempts) < 4 or beat.consecutive_failures != 0) \
                        and time.time() < deadline:
                    time.sleep(0.01)
            self.assertEqual(beat.consecutive_failures, 0)
        self.assertGreaterEqual(len(attempts), 4)
        self.assertEqual(errors[:2], [("db busy 1", 1), ("db busy 2", 2)])
        self.assertEqual(len(errors), 2)

    def test_heartbeat_on_error_exception_is_contained(self):
        attempts = []

        def renew(db, ticket_id, lease):
            attempts.append(ticket_id)
            raise RuntimeError("db busy")

        def bad_on_error(exc, consecutive):
            raise ValueError("logger broken")

        with mock.patch.object(fixer.ledger, "renew_lease",
                               side_effect=renew), \
                fixer._Heartbeat(self.db, "T-1", 900, 0.005,
                                 on_error=bad_on_error):
            deadline = time.time() + 2
            while len(attempts) < 2 and time.time() < deadline:
                time.sleep(0.01)
        self.assertGreaterEqual(len(attempts), 2)

    def test_fix_next_logs_heartbeat_failures(self):
        agent = self.write_agent(
            "import time\n"
            "time.sleep(0.05)\n"
            "with open('app.py', 'a', encoding='utf-8') as fh:\n"
            "    fh.write('# fixed\\n')\n")
        events = []

        def failing_renew(db, ticket_id, lease):
            raise RuntimeError("db busy")

        with mock.patch.object(fixer.ledger, "renew_lease",
                               side_effect=failing_renew):
            result = self.fix(agent, heartbeat_seconds=0.005,
                              log=lambda e, **f: events.append((e, f)))
        self.assertTrue(result["ok"], result)
        beats = [fields for event, fields in events
                 if event == "fixer.heartbeat_failed"]
        self.assertTrue(beats)
        self.assertEqual(beats[0]["ticket"], "T-1")
        self.assertEqual(beats[0]["consecutive"], 1)
        self.assertIn("db busy", beats[0]["detail"])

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

    def test_invoke_agent_timeout_handles_missing_process_and_kill_fallback(self):
        proc = mock.Mock(pid=1234)
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(["cmd"], 5),
            subprocess.TimeoutExpired(["cmd"], 5),
            ("out", "err"),
        ]
        with mock.patch.object(fixer.subprocess, "Popen",
                               return_value=proc), \
                mock.patch.object(fixer.os, "killpg",
                                  side_effect=ProcessLookupError), \
                mock.patch.dict(os.environ, {"NM_AGENT_TIMEOUT_SECONDS": "5"}), \
                self.assertRaises(subprocess.TimeoutExpired) as ctx:
            fixer.invoke_agent(
                {"id": "T-1", "title": "smell", "file": "app.py",
                 "line": 1},
                repo_dir=self.repo)
        proc.kill.assert_called_once()
        self.assertEqual(ctx.exception.output, "out")
        self.assertEqual(ctx.exception.stderr, "err")

    def test_agent_timeout_env_parsing_and_fail_closed(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NM_AGENT_TIMEOUT_SECONDS", None)
            self.assertEqual(fixer.agent_timeout_seconds(), 900.0)
        with mock.patch.dict(os.environ, {"NM_AGENT_TIMEOUT_SECONDS": "12.5"}):
            self.assertEqual(fixer.agent_timeout_seconds(), 12.5)
        for raw in ("lots", "-1", "0", "nan", "inf"):
            with mock.patch.dict(os.environ,
                                 {"NM_AGENT_TIMEOUT_SECONDS": raw}), \
                    self.assertRaises(ValueError, msg=raw):
                fixer.agent_timeout_seconds()
        with mock.patch.dict(os.environ, {
            "NM_AGENT_TIMEOUT_SECONDS": "lots",
            "NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50",
        }), self.assertRaises(ValueError):
            self.fix(self.write_agent("pass\n"))
        row = ledger.list_tickets(self.db)[0]
        self.assertEqual((row["status"], row["attempts"], row["cost_cny"]),
                         ("open", 0, 0))

    def test_agent_timeout_kills_process_group_and_grandchild(self):
        late = self.repo / "late_child.txt"
        child = (
            "import time; "
            f"from pathlib import Path; time.sleep(1.5); "
            f"Path({str(late)!r}).write_text('leaked', encoding='utf-8')"
        )
        agent = self.write_agent(
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
            "time.sleep(60)\n")
        env = {"NM_BUDGET_CNY": "28", "NM_TICKET_RESERVE_CNY": "0.50",
               "NM_AGENT_TIMEOUT_SECONDS": "0.5"}
        with mock.patch.dict(os.environ, env):
            result = self.fix(agent)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "agent_error")
        time.sleep(1.5)
        self.assertFalse(late.exists())

    def test_fail_ticket_checks_out_base_when_different(self):
        events = []
        with mock.patch.object(
                fixer, "git",
                return_value=SimpleNamespace(returncode=0, stdout="", stderr="")
        ) as git_mock:
            result = fixer._fail_ticket(
                self.db, self.repo, "T-1", "fix/T-1", "main",
                lambda event, **fields: events.append((event, fields)),
                False, "branch_failed", "branch failed", "detail")
        git_mock.assert_called_once_with(self.repo, "checkout", "main")
        self.assertEqual(result, {"ticket": "T-1", "ok": False,
                                  "branch": "fix/T-1",
                                  "reason": "branch_failed"})
        self.assertEqual(events[0][0], "fixer.failed")
        self.assertEqual(events[0][1]["detail"], "detail")

    def test_budget_guard_returns_none_when_affordable(self):
        with mock.patch.object(fixer.budget, "can_afford", return_value=True) as can:
            result = fixer._budget_guard(
                self.db, {"severity": "INFO"}, "T-1", "fix/T-1",
                lambda event, **fields: None)
        self.assertIsNone(result)
        can.assert_called_once_with(self.db, severity="INFO")

    def test_budget_guard_exhausted_releases_ticket_and_emits(self):
        events = []
        with mock.patch.object(fixer.budget, "can_afford", return_value=False), \
                mock.patch.object(fixer.budget, "spent_cny", return_value=1.234), \
                mock.patch.object(fixer.budget, "cap_cny", return_value=2.0):
            result = fixer._budget_guard(
                self.db, {"severity": "INFO"}, "T-1", "fix/T-1",
                lambda event, **fields: events.append((event, fields)))
        self.assertEqual(result, {"ticket": "T-1", "ok": False,
                                  "branch": "fix/T-1",
                                  "reason": "budget_exhausted"})
        self.assertEqual(events, [("fixer.budget_exhausted", {
            "ticket": "T-1", "spent_cny": 1.23, "cap_cny": 2.0})])

    def test_prepare_fix_branch_checkout_failure_clears_branch(self):
        emitted = []
        failures = []

        def fail(reason, note, detail=None):
            failures.append((reason, note, detail))
            return {"ticket": "T-1", "ok": False, "branch": "fix/T-1",
                    "reason": reason}

        checkout = SimpleNamespace(returncode=1, stdout="", stderr="checkout boom")
        with mock.patch.object(fixer, "_checkout_fix_branch",
                               return_value=(checkout, False)):
            result = fixer._prepare_fix_branch(
                self.repo, "T-1", "fix/T-1", "main", fail,
                lambda event, **fields: emitted.append((event, fields)))
        self.assertEqual(result, {"ticket": "T-1", "ok": False,
                                  "branch": None, "reason": "branch_failed"})
        self.assertEqual(failures, [("branch_failed", "branch failed",
                                      "checkout boom")])

    def test_every_function_is_fully_type_annotated(self):
        functions = [
            obj for name, obj in inspect.getmembers(fixer, inspect.isfunction)
            if obj.__module__ == fixer.__name__
        ]
        methods = [
            obj
            for _, cls in inspect.getmembers(fixer, inspect.isclass)
            if cls.__module__ == fixer.__name__
            for _, obj in inspect.getmembers(cls, inspect.isfunction)
        ]
        self.assertTrue(functions)
        self.assertTrue(methods)
        for func in [*functions, *methods]:
            with self.subTest(func=func.__qualname__):
                hints = typing.get_type_hints(func)
                self.assertIn("return", hints)
                self.assertIsNot(hints["return"], typing.Any)
                for param in inspect.signature(func).parameters.values():
                    if param.name in ("self", "cls"):
                        continue
                    self.assertIn(param.name, hints)
                    self.assertIsNot(param.annotation, inspect.Parameter.empty)

    def test_every_nested_function_is_type_annotated(self):
        tree = ast.parse(Path(fixer.__file__).read_text(encoding="utf-8"))
        defs = [node for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.assertTrue(defs)
        for node in defs:
            with self.subTest(func=node.name):
                self.assertIsNotNone(node.returns)
                for arg in (*node.args.posonlyargs, *node.args.args,
                            *node.args.kwonlyargs):
                    if arg.arg in ("self", "cls"):
                        continue
                    self.assertIsNotNone(arg.annotation)
                if node.args.vararg is not None:
                    self.assertIsNotNone(node.args.vararg.annotation)
                if node.args.kwarg is not None:
                    self.assertIsNotNone(node.args.kwarg.annotation)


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
    def test_every_function_is_fully_type_annotated(self):
        functions = [
            obj for name, obj in inspect.getmembers(chronicler, inspect.isfunction)
            if obj.__module__ == chronicler.__name__
        ]
        self.assertTrue(functions)
        for func in functions:
            with self.subTest(func=func.__qualname__):
                hints = typing.get_type_hints(func)
                self.assertIn("return", hints)
                self.assertIsNot(hints["return"], typing.Any)
                for param in inspect.signature(func).parameters.values():
                    if param.name in ("self", "cls"):
                        continue
                    self.assertIn(param.name, hints)
                    self.assertIsNot(param.annotation, inspect.Parameter.empty)

    def test_every_nested_function_is_type_annotated(self):
        tree = ast.parse(Path(chronicler.__file__).read_text(encoding="utf-8"))
        defs = [node for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.assertTrue(defs)
        for node in defs:
            with self.subTest(func=node.name):
                self.assertIsNotNone(node.returns)
                for arg in (*node.args.posonlyargs, *node.args.args,
                            *node.args.kwonlyargs):
                    if arg.arg in ("self", "cls"):
                        continue
                    self.assertIsNotNone(arg.annotation)
                if node.args.vararg is not None:
                    self.assertIsNotNone(node.args.vararg.annotation)
                if node.args.kwarg is not None:
                    self.assertIsNotNone(node.args.kwarg.annotation)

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
        self.assertIn("| T-2 | failed one | - | failed | 0 | ¥0.00 | - |", text)
        self.assertIn("needs human", text)
        self.assertIn("| Attempts | Cost | Branch |", text)
        self.assertIn("Totals: attempts 0, cost ¥0.00", text)
    
    def test_html_report_escapes_fields_and_is_self_contained(self):
        malicious = '<script>alert("x")</script> & <b>bold</b>'
        ledger.add_ticket(self.db, "T-1", malicious,
                          file="app.py", line=3)
        ledger.add_ticket(self.db, "T-2", "failed one")
        ledger.add_ticket(self.db, "T-3", "stuck one")
        ledger.add_ticket(self.db, "T-4", "pending one")
        ledger.mark_done(self.db, "T-1")
        ledger.mark_failed(self.db, "T-2")
        ledger.mark_escalated(self.db, "T-3", "needs <human>")
        out = chronicler.write_html_report(self.db, self.root / "r.html")
        self.assertEqual(out, self.root / "r.html")
        text = out.read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", text)
        self.assertIn("<style>", text)
        self.assertNotIn("<script>", text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; "
                      "&amp; &lt;b&gt;bold&lt;/b&gt;", text)
        self.assertIn("needs &lt;human&gt;", text)
        for label in ("Fixed", "Failed", "Escalated", "Outstanding",
                      "Cost", "Actual cost"):
            self.assertIn(f'<div class="label">{label}</div>', text)
        for title in ("Fixed", "Failed", "Escalated (needs a human)",
                      "Outstanding"):
            self.assertIn(f"<h2>{title}</h2>", text)
        self.assertIn("<th>Ticket</th>", text)
        self.assertIn("<th>Next step</th>", text)
        self.assertIn("<td>T-4</td>", text)

    def test_next_actions_reports_counts_and_ids_from_inputs(self):
        tickets = [
            {"id": "T-1", "status": "escalated", "lease_until": None},
            {"id": "T-2", "status": "escalated", "lease_until": None},
            {"id": "T-3", "status": "failed", "lease_until": None},
            {"id": "T-4", "status": "claimed", "lease_until": 50.0},
            {"id": "T-5", "status": "claimed", "lease_until": 500.0},
            {"id": "T-6", "status": "claimed", "lease_until": None},
        ]
        lines = chronicler.next_actions(tickets, 3, now_epoch=100.0)
        self.assertEqual(lines, [
            "- Escalated: 2 ticket(s) need a human (T-1, T-2)",
            "- Failed retry candidates: 1 (T-3); run `night-medic retry-failed`",
            "- Budget remaining calls: 3",
            "- Stale claimed leases: 2 (T-4, T-6); run `night-medic recover`",
        ])
        self.assertEqual(chronicler.next_actions([], -1, now_epoch=0.0), [
            "- Escalated: 0 ticket(s) need a human",
            "- Failed retry candidates: 0",
            "- Budget remaining calls: 0",
            "- Stale claimed leases: 0",
        ])

    def test_report_includes_next_actions_section(self):
        ledger.add_ticket(self.db, "T-3", "stale claimed one")
        ledger.claim_next(self.db, lease_seconds=-1, branch="fix/T-3")
        ledger.add_ticket(self.db, "T-1", "escalated one")
        ledger.add_ticket(self.db, "T-2", "failed one")
        ledger.mark_escalated(self.db, "T-1", "needs human")
        ledger.mark_failed(self.db, "T-2")
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertIn("## Next actions", text)
        self.assertIn("- Escalated: 1 ticket(s) need a human (T-1)", text)
        self.assertIn("- Failed retry candidates: 1 (T-2)", text)
        self.assertIn("- Budget remaining calls: 56", text)
        self.assertIn("- Stale claimed leases: 1 (T-3)", text)
        self.assertLess(text.index("## Next actions"),
                        text.index("Totals: attempts"))

    def test_escalated_report_maps_reasons_to_next_steps(self):
        expected = {
            "fix committed on fix/T-1 but not merged: merge_failed":
                "resolve merge conflict on the fix branch and merge it",
            "fix committed on fix/T-1 but not merged: quality_gate_failed":
                "fix quality gate failures, then merge the fix branch",
            "fix committed on fix/T-1 but not merged: gate_not_configured":
                "configure the Sonar gate, then rerun the ticket",
            "lease expired after 2 attempt(s); escalated":
                "inspect the fix branch for partial work and retry",
            "needs human": "inspect branch and note",
            "": "inspect branch and note",
        }
        for note, step in expected.items():
            with self.subTest(note=note):
                self.assertEqual(chronicler._escalation_next_step(note), step)

    def test_report_escalated_table_includes_next_step_column(self):
        ledger.add_ticket(self.db, "T-1", "merge issue")
        ledger.add_ticket(self.db, "T-2", "gate issue")
        ledger.mark_escalated(
            self.db, "T-1",
            "fix committed on fix/T-1 but not merged: merge_failed")
        ledger.mark_escalated(self.db, "T-2", "needs human")
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertIn("| Note | Attempts | Cost | Branch | Next step |", text)
        self.assertIn(
            "| T-1 | merge issue | - | fix committed on fix/T-1 but not merged: "
            "merge_failed | 0 | ¥0.00 | - | "
            "resolve merge conflict on the fix branch and merge it |", text)
        self.assertIn(
            "| T-2 | gate issue | - | needs human | 0 | ¥0.00 | - | "
            "inspect branch and note |", text)

    def test_report_includes_attempts_cost_branch_and_totals(self):
        ledger.add_ticket(self.db, "T-1", "claimed one")
        ledger.claim_next(self.db, lease_seconds=30, branch="fix/T-1")
        ledger.add_cost(self.db, "T-1", 0.25)
        ledger.mark_done(self.db, "T-1")
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertIn("| T-1 | claimed one | - | done | 1 | ¥0.25 | fix/T-1 |", text)
        self.assertIn("Totals: attempts 1, cost ¥0.25", text)

    def test_report_cost_section_breaks_down_tickets_with_bars(self):
        for ticket_id, cost, actual in (("T-1", 0.25, 0.10),
                                        ("T-2", 1.00, 0.40),
                                        ("T-3", 0.50, 0.20)):
            ledger.add_ticket(self.db, ticket_id, "cost one")
            ledger.add_cost(self.db, ticket_id, cost)
            ledger.add_actual_cost(self.db, ticket_id, actual)
            ledger.mark_done(self.db, ticket_id)
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertIn("## Cost", text)
        self.assertIn("- Reserve vs actual: ¥1.75 recorded (reserve) vs "
                      "¥0.70 actual spend", text)
        lines = text.splitlines()
        t2 = next(line for line in lines if line.startswith("- T-2:"))
        t3 = next(line for line in lines if line.startswith("- T-3:"))
        t1 = next(line for line in lines if line.startswith("- T-1:"))
        self.assertLess(lines.index(t2), lines.index(t3))
        self.assertLess(lines.index(t3), lines.index(t1))
        self.assertIn("¥1.00 " + "#" * 20, t2)
        self.assertIn("¥0.50 " + "#" * 10, t3)
        self.assertIn("¥0.25 " + "#" * 5, t1)

    def test_report_summary_shows_shift_window(self):
        ledger.add_ticket(self.db, "T-1", "done one")
        ledger.claim_next(self.db, lease_seconds=30)
        ledger.mark_done(self.db, "T-1")
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertIn("- Shift window: ", text)
        self.assertNotIn("- Shift window: -\n", text)

    def test_report_shows_recorded_and_actual_totals(self):
        ledger.add_ticket(self.db, "T-1", "claimed one")
        ledger.claim_next(self.db, lease_seconds=30, branch="fix/T-1")
        ledger.add_cost(self.db, "T-1", 0.50)
        ledger.add_actual_cost(self.db, "T-1", 0.126)
        ledger.mark_done(self.db, "T-1")
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertIn("Actual cost: ¥0.13", text)
        self.assertIn("Totals: attempts 1, cost ¥0.50, actual cost ¥0.13", text)

    def test_report_writes_dated_archive_next_to_target_and_notes_it(self):
        ledger.add_ticket(self.db, "T-1", "done one")
        ledger.mark_done(self.db, "T-1")
        before = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out = chronicler.write_report(self.db, self.root / "r.md")
        after = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        text = out.read_text(encoding="utf-8")
        archives = sorted(self.root.glob("*-morning-report.md"))
        self.assertEqual(len(archives), 1)
        archive = archives[0]
        self.assertRegex(archive.name, r"^\d{4}-\d{2}-\d{2}-morning-report\.md$")
        self.assertIn(archive.name[:10], {before, after})
        self.assertEqual(archive.parent, out.parent)
        self.assertEqual(archive.read_text(encoding="utf-8"), text)
        self.assertIn(f"Archive: {archive}", text)
        self.assertTrue(text.rstrip("\n").splitlines()[-1].startswith("Archive: "))

    def test_report_writes_json_alongside_markdown_and_notes_it(self):
        ledger.add_ticket(self.db, "T-1", "done one")
        ledger.add_ticket(self.db, "T-2", "failed one")
        ledger.add_ticket(self.db, "T-3", "escalated one")
        ledger.add_ticket(self.db, "T-4", "open one")
        ledger.add_cost(self.db, "T-1", 0.25)
        ledger.add_actual_cost(self.db, "T-1", 0.10)
        ledger.mark_done(self.db, "T-1")
        ledger.mark_failed(self.db, "T-2")
        ledger.mark_escalated(self.db, "T-3", "needs human")
        out = chronicler.write_report(
            self.db, self.root / "reports" / "morning-report.md")
        json_path = self.root / "reports" / "morning-report.json"
        self.assertTrue(json_path.exists())
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["summary"], {
            "fixed": 1, "failed": 1, "escalated": 1, "outstanding": 1,
        })
        self.assertEqual([t["id"] for t in payload["tickets"]["fixed"]], ["T-1"])
        self.assertEqual([t["id"] for t in payload["tickets"]["failed"]], ["T-2"])
        self.assertEqual(
            [t["id"] for t in payload["tickets"]["escalated"]], ["T-3"])
        self.assertEqual(
            [t["id"] for t in payload["tickets"]["outstanding"]], ["T-4"])
        self.assertEqual(payload["cost"]["recorded_cny"], 0.25)
        self.assertEqual(payload["cost"]["actual_cny"], 0.1)
        generated = datetime.fromisoformat(payload["generated_at"])
        self.assertIsNotNone(generated.tzinfo)
        text = out.read_text(encoding="utf-8")
        self.assertIn(f"JSON: {json_path}", text)

    def test_report_delta_against_previous_day_archive(self):
        yesterday = (datetime.now(timezone.utc)
                     - timedelta(days=1)).strftime("%Y-%m-%d")
        previous = self.root / f"{yesterday}-morning-report.md"
        previous.write_text(
            "# Night Medic morning report\n\n## Summary\n\n"
            "- Fixed: 2\n- Failed: 3\n- Escalated: 1\n"
            "- Cost: ¥1.50 of ¥5.00 budget\n",
            encoding="utf-8")
        ledger.add_ticket(self.db, "T-1", "done one")
        ledger.add_cost(self.db, "T-1", 0.25)
        ledger.mark_done(self.db, "T-1")
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertIn("## Delta", text)
        self.assertIn("- Fixed: -1 (previous 2)", text)
        self.assertIn("- Failed: -3 (previous 3)", text)
        self.assertIn("- Escalated: -1 (previous 1)", text)
        self.assertIn("- Cost: -¥1.25 (previous ¥1.50)", text)

    def test_report_without_previous_archive_has_no_delta_section(self):
        ledger.add_ticket(self.db, "T-1", "done one")
        ledger.mark_done(self.db, "T-1")
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertNotIn("## Delta", text)

    def test_report_corrupt_previous_archive_has_no_delta_section(self):
        yesterday = (datetime.now(timezone.utc)
                     - timedelta(days=1)).strftime("%Y-%m-%d")
        previous = self.root / f"{yesterday}-morning-report.md"
        previous.write_bytes(b"\xff not a summary")
        ledger.add_ticket(self.db, "T-1", "done one")
        ledger.mark_done(self.db, "T-1")
        out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertNotIn("## Delta", text)
        self.assertIn("## Fixed", text)

    def _write_synthetic_log(self, lines):
        path = self.root / "logs" / "synthetic.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_report_timeline_buckets_events_by_hour(self):
        log_path = self._write_synthetic_log([
            json.dumps({"ts": "2026-12-20T10:04:10+00:00",
                        "event": "fixer.claimed", "ticket": "T-1"}),
            json.dumps({"ts": "2026-12-20T10:20:00+00:00",
                        "event": "fixer.failed", "ticket": "T-2"}),
            json.dumps({"ts": "2026-12-20T10:30:00+00:00",
                        "event": "fixer.claimed", "ticket": "T-3"}),
            json.dumps({"ts": "2026-12-20T11:05:00+00:00",
                        "event": "run_one.merged", "ticket": "T-1"}),
            json.dumps({"ts": "2026-12-20T11:06:00+00:00",
                        "event": "scout.done", "added": 2}),
        ])
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      log_path=log_path)
        text = out.read_text(encoding="utf-8")
        self.assertIn("## Timeline", text)
        self.assertIn("| Hour | Claimed | Merged | Failed |", text)
        self.assertIn("| 2026-12-20 10:00 UTC | 2 | 0 | 1 |", text)
        self.assertIn("| 2026-12-20 11:00 UTC | 0 | 1 | 0 |", text)
        self.assertLess(text.index("2026-12-20 10:00 UTC"),
                        text.index("2026-12-20 11:00 UTC"))

    def test_report_timeline_honors_nm_log_path_env(self):
        log_path = self._write_synthetic_log([
            json.dumps({"ts": "2026-12-20T09:00:00Z",
                        "event": "fixer.claimed", "ticket": "T-1"}),
        ])
        with mock.patch.dict(os.environ, {"NM_LOG_PATH": str(log_path)}):
            out = chronicler.write_report(self.db, self.root / "r.md")
        text = out.read_text(encoding="utf-8")
        self.assertIn("| 2026-12-20 09:00 UTC | 1 | 0 | 0 |", text)

    def test_report_missing_log_degrades_to_timeline_note(self):
        missing = self.root / "logs" / "absent.jsonl"
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      log_path=missing)
        text = out.read_text(encoding="utf-8")
        self.assertIn("## Timeline", text)
        self.assertIn("Timeline unavailable: log not found", text)
        self.assertIn("## Fixed", text)
        self.assertIn("Archive: ", text)

    def test_report_corrupt_log_degrades_to_timeline_note(self):
        log_path = self._write_synthetic_log([
            "{not valid json",
            json.dumps(["not", "an", "object"]),
            json.dumps({"ts": "not-a-timestamp",
                        "event": "fixer.claimed"}),
        ])
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      log_path=log_path)
        text = out.read_text(encoding="utf-8")
        self.assertIn("## Timeline", text)
        self.assertIn("Timeline unavailable: log is corrupt", text)
        self.assertIn("## Fixed", text)

    def test_report_corrupt_log_with_valid_lines_still_buckets(self):
        log_path = self._write_synthetic_log([
            "{broken",
            json.dumps({"ts": "2026-12-20T12:15:00+00:00",
                        "event": "fixer.failed", "ticket": "T-1"}),
        ])
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      log_path=log_path)
        text = out.read_text(encoding="utf-8")
        self.assertIn("| 2026-12-20 12:00 UTC | 0 | 0 | 1 |", text)
        self.assertIn("Skipped 1 unreadable log line(s).", text)

    def test_report_evidence_lists_log_paths_and_event_counts(self):
        log_dir = self.root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        run_log = log_dir / "run.jsonl"
        run_log.write_text(
            json.dumps({"ts": "2026-12-20T10:00:00Z", "event": "a"}) + "\n"
            + json.dumps({"ts": "2026-12-20T10:01:00Z", "event": "b"}) + "\n"
            + "{broken\n",
            encoding="utf-8",
        )
        shift_log = log_dir / "night-shift.jsonl"
        shift_log.write_text(
            json.dumps({"round": 1}) + "\n", encoding="utf-8")
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      log_path=run_log)
        text = out.read_text(encoding="utf-8")
        self.assertIn("## Evidence", text)
        self.assertIn(
            f"- run: `{run_log}` (2 event(s), 1 unreadable line(s))", text)
        self.assertIn(
            f"- night-shift: `{shift_log}` (1 event(s))", text)
        self.assertLess(text.index("## Timeline"), text.index("## Evidence"))
        self.assertLess(text.index("## Evidence"), text.index("## Fixed"))

    def test_report_surfaces_unknown_actual_cost_event_count(self):
        log_path = self._write_synthetic_log([
            json.dumps({"ts": "2026-12-20T10:00:00Z",
                        "event": "fixer.actual_cost_unknown", "ticket": "T-1"}),
            json.dumps({"ts": "2026-12-20T10:05:00Z",
                        "event": "fixer.actual_cost_unknown", "ticket": "T-2"}),
        ])
        ledger.add_ticket(self.db, "T-1", "done one")
        ledger.mark_done(self.db, "T-1")
        out = chronicler.write_report(
            self.db, self.root / "reports" / "morning-report.md",
            log_path=log_path)
        text = out.read_text(encoding="utf-8")
        self.assertIn("- Unknown actual cost: 2 ticket(s)", text)
        payload = json.loads(
            (self.root / "reports" / "morning-report.json").read_text(
                encoding="utf-8"))
        self.assertEqual(payload["cost"]["actual_cost_unknown"], 2)

    def test_report_evidence_is_defensive_when_logs_missing(self):
        missing = self.root / "logs" / "absent.jsonl"
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      log_path=missing)
        text = out.read_text(encoding="utf-8")
        self.assertIn("## Evidence", text)
        self.assertIn(f"- run: `{missing}` (not found)", text)
        self.assertNotIn("- night-shift:", text)
        self.assertIn("## Fixed", text)

    def test_unknown_cost_count_handles_missing_log(self):
        missing = self.root / "logs" / "absent.jsonl"
        self.assertEqual(chronicler._unknown_cost_count(missing), 0)

    def test_unknown_cost_count_skips_blank_and_bad_lines(self):
        log_path = self._write_synthetic_log([
            "",
            "   ",
            "{broken",
            json.dumps(["not", "an", "object"]),
            json.dumps({"event": "fixer.claimed"}),
            json.dumps({"event": "fixer.actual_cost_unknown"}),
        ])
        self.assertEqual(chronicler._unknown_cost_count(log_path), 1)

    def test_parse_hour_handles_blank_invalid_and_timezone_variants(self):
        for raw in (None, 123, "", "   ", "not-a-timestamp"):
            with self.subTest(raw=raw):
                self.assertIsNone(chronicler._parse_hour(raw))
        self.assertEqual(chronicler._parse_hour("2026-12-20T10:04:10Z"),
                         "2026-12-20 10:00 UTC")
        self.assertEqual(chronicler._parse_hour("2026-12-20T10:04:10"),
                         "2026-12-20 10:00 UTC")
        self.assertEqual(
            chronicler._parse_hour("2026-12-20T12:04:10+02:00"),
            "2026-12-20 10:00 UTC")

    def test_report_evidence_handles_unreadable_log(self):
        log_dir = self.root / "logs" / "run.jsonl"
        log_dir.mkdir(parents=True)
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      log_path=log_dir)
        text = out.read_text(encoding="utf-8")
        self.assertIn(f"- run: `{log_dir}` (unreadable:", text)
        self.assertIn("## Fixed", text)

    def test_report_evidence_ignores_blank_lines(self):
        log_dir = self.root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        run_log = log_dir / "run.jsonl"
        run_log.write_text(
            "\n   \n" + json.dumps({"ts": "2026-12-20T10:00:00Z",
                                    "event": "a"}) + "\n",
            encoding="utf-8")
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      log_path=run_log)
        text = out.read_text(encoding="utf-8")
        self.assertIn(f"- run: `{run_log}` (1 event(s))", text)

    def test_parse_summary_fields_ignores_lines_without_colon(self):
        self.assertEqual(
            chronicler._parse_summary_fields("- Fixed: 2\n- not a field\n"),
            {"fixed": 2})

    def test_find_previous_archive_returns_none_on_glob_error(self):
        with mock.patch.object(Path, "glob", side_effect=OSError("denied")):
            self.assertIsNone(
                chronicler._find_previous_archive(self.root / "r.md",
                                                  "2026-12-21"))

    def test_find_previous_archive_picks_latest_previous_dated_archive(self):
        older = self.root / "2026-12-19-morning-report.md"
        newer = self.root / "2026-12-20-morning-report.md"
        ignored = self.root / "2026-12-20-other.md"
        today = self.root / "2026-12-21-morning-report.md"
        future = self.root / "2026-12-22-morning-report.md"
        for path in (newer, older, ignored, today, future):
            path.write_text("", encoding="utf-8")
        self.assertEqual(
            chronicler._find_previous_archive(self.root / "r.md",
                                              "2026-12-21"),
            newer)

    def test_find_previous_archive_returns_none_when_no_earlier_archive(self):
        for name in ("2026-12-20-other.md",
                     "2026-12-21-morning-report.md",
                     "2026-12-22-morning-report.md"):
            (self.root / name).write_text("", encoding="utf-8")
        self.assertIsNone(
            chronicler._find_previous_archive(self.root / "r.md",
                                              "2026-12-21"))


class BudgetAnnotationTests(unittest.TestCase):
    def test_every_function_is_fully_type_annotated(self):
        functions = [
            obj for name, obj in inspect.getmembers(budget, inspect.isfunction)
            if obj.__module__ == budget.__name__
        ]
        self.assertTrue(functions)
        for func in functions:
            with self.subTest(func=func.__qualname__):
                hints = typing.get_type_hints(func)
                self.assertIn("return", hints)
                self.assertIsNot(hints["return"], typing.Any)
                for param in inspect.signature(func).parameters.values():
                    if param.name in ("self", "cls"):
                        continue
                    self.assertIn(param.name, hints)
                    self.assertIsNot(param.annotation, inspect.Parameter.empty)

    def test_every_nested_function_is_type_annotated(self):
        tree = ast.parse(Path(budget.__file__).read_text(encoding="utf-8"))
        defs = [node for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        self.assertTrue(defs)
        for node in defs:
            with self.subTest(func=node.name):
                self.assertIsNotNone(node.returns)
                for arg in (*node.args.posonlyargs, *node.args.args,
                            *node.args.kwonlyargs):
                    if arg.arg in ("self", "cls"):
                        continue
                    self.assertIsNotNone(arg.annotation)
                if node.args.vararg is not None:
                    self.assertIsNotNone(node.args.vararg.annotation)
                if node.args.kwarg is not None:
                    self.assertIsNotNone(node.args.kwarg.annotation)


class ModuleEntryPointTests(TempDbCase):
    def run_module(self, *args):
        env = os.environ.copy()
        env["NM_LOG_PATH"] = str(self.root / "logs" / "run.jsonl")
        return subprocess.run(  # noqa: S603 - fixed argv list, no shell; module invocation
            [sys.executable, "-m", "night_medic", *args],
            cwd=Path(__file__).resolve().parents[1],
            env=env, text=True, capture_output=True,
        )

    def test_help_lists_commands(self):
        proc = self.run_module("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("night-medic", proc.stdout)
        self.assertIn("status", proc.stdout)

    def test_version_flag_prints_version(self):
        proc = self.run_module("--version")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), __version__)

    def test_status_runs_against_temp_db(self):
        proc = self.run_module("status", "--db", self.db)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("open: 0", proc.stdout)
        self.assertIn("cost:", proc.stdout)
        self.assertTrue(Path(self.db).exists())


class ChroniclerStashReportTests(GitRepoCase):
    def _make_stash(self, name):
        (self.repo / f"{name}.txt").write_text("rescued\n", encoding="utf-8")
        self.git("stash", "push", "-u", "-m", name)

    def test_report_lists_recovery_and_failed_stashes_in_escalated_footer(self):
        recovery = "night-medic-recovery-20260101T000000Z"
        failed = "night-medic-failed-T-1-20260101T000000Z"
        self._make_stash(recovery)
        self._make_stash(failed)
        self._make_stash("unrelated-experiment")
        ledger.add_ticket(self.db, "T-1", "stuck one")
        ledger.mark_escalated(self.db, "T-1", "needs human")
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      repo_dir=self.repo)
        text = out.read_text(encoding="utf-8")
        self.assertIn("Recovery stashes", text)
        self.assertIn(recovery, text)
        self.assertIn(failed, text)
        self.assertNotIn("unrelated-experiment", text)
        self.assertLess(text.index("## Escalated (needs a human)"),
                        text.index(recovery))

    def test_report_with_no_stashes_shows_none_footer(self):
        out = chronicler.write_report(self.db, self.root / "r.md",
                                      repo_dir=self.repo)
        text = out.read_text(encoding="utf-8")
        self.assertIn("Recovery stashes", text)
        self.assertIn("_None._", text)

    def test_report_command_threads_repo_into_stash_footer(self):
        recovery = "night-medic-recovery-20260101T000000Z"
        self._make_stash(recovery)
        out_path = self.root / "reports" / "morning.md"
        rc, _out, _err = capture(
            cli.cmd_report,
            SimpleNamespace(db=self.db, repo=str(self.repo),
                            out=str(out_path)))
        self.assertEqual(rc, 0)
        self.assertIn(recovery, out_path.read_text(encoding="utf-8"))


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
