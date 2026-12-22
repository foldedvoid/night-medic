import ast
import inspect
import re
import tempfile
import unittest
from pathlib import Path

from night_medic import budget, cli, fixer, gatekeeper, ledger
from sample_target.calc import safe_divide

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"


def _read():
    return README.read_text(encoding="utf-8")


def _code_nm_tokens():
    """Every NM_* token appearing in shipped code (Python, scripts, dispatcher)."""
    paths = [
        *sorted((ROOT / "night_medic").glob("*.py")),
        *sorted((ROOT / "scripts").glob("*.sh")),
        ROOT / "omega-agent" / "dispatch.ts",
    ]
    tokens = set()
    for path in paths:
        tokens.update(re.findall(r"NM_[A-Z0-9_]+", path.read_text(encoding="utf-8")))
    return tokens


class ReadmeDocsTests(unittest.TestCase):
    def test_architecture_diagram_covers_the_pipeline(self):
        text = _read()
        self.assertIn("## Architecture", text)
        block = re.search(r"```mermaid\n(.*?)```", text, re.S)
        self.assertIsNotNone(block, "README lacks a mermaid diagram")
        diagram = block.group(1)
        self.assertIn("flowchart", diagram)
        for stage in (
            "Omega dispatcher",
            "SQLite ledger",
            "Tirion fixer",
            "Tests + Sonar gate",
            "Merge",
            "Morning report",
        ):
            self.assertIn(stage, diagram, f"diagram missing stage: {stage}")

    def test_night_shift_runbook_has_required_steps(self):
        text = _read()
        self.assertIn("## Night-shift runbook", text)
        runbook = text.split("## Night-shift runbook", 1)[1].split("\n## ", 1)[0]
        for step in (
            "Seed the pool",
            "Pilot",
            "Launch",
            "Watchdog",
            "Morning checks",
        ):
            self.assertIn(step, runbook, f"runbook missing step: {step}")

    def test_runbook_documents_floor_plan_ensure_cron_and_persisted_budget(self):
        text = _read()
        runbook = text.split("## Night-shift runbook", 1)[1].split("\n## ", 1)[0]
        for expected in (
            "NM_BALANCE_FLOOR_CNY",
            "logs/shift-plan.json",
            "scripts/ensure_cron.sh",
            "logs/budget-cny.txt",
            "logs/reserve-cny.txt",
            "logs/balance-floor-cny.txt",
        ):
            self.assertIn(expected, runbook, f"runbook missing: {expected}")

    def test_watchdog_env_vars_match_script_defaults(self):
        text = _read()
        script = (ROOT / "scripts" / "night_watchdog.sh").read_text(encoding="utf-8")
        for var in ("NM_WATCHDOG_MAX_RESTARTS", "NM_WATCHDOG_POLL_INTERVAL"):
            match = re.search(rf'{var}:-([0-9]+)', script)
            self.assertIsNotNone(match, f"watchdog script does not set {var} default")
            expected = match.group(1)
            row = re.search(
                rf'^\| `{var}` \| `([0-9]+)` \| `scripts/night_watchdog.sh` \|',
                text,
                re.M,
            )
            self.assertIsNotNone(row, f"README env table missing {var}")
            self.assertEqual(row.group(1), expected, f"README default for {var} is stale")
        runbook = text.split("## Night-shift runbook", 1)[1].split("\n## ", 1)[0]
        for var in ("NM_WATCHDOG_MAX_RESTARTS", "NM_WATCHDOG_POLL_INTERVAL"):
            self.assertIn(var, runbook, f"runbook missing {var}")

    def test_env_table_documents_every_nm_var_read_by_code(self):
        text = _read()
        # NM_COST_CNY is an agent output marker parsed by fixer.py, not an env var.
        expected = _code_nm_tokens() - {"NM_COST_CNY"}
        documented = set(
            re.findall(r"^\| `(NM_[A-Z0-9_]+)` \|", text, re.M)
        )
        self.assertEqual(
            documented,
            expected,
            "README env-var table must match the NM_* variables the code reads",
        )

    def test_tools_used_section_documents_omega_scheduling_and_shift_log(self):
        text = _read()
        self.assertIn("## Tools used", text)
        tools = text.split("## Tools used", 1)[1]
        for expected in (
            "omega-agent/dispatch.ts",
            "JSON Lines",
            "checkpoint",
            "retry",
            "scripts/findings.py",
            "scripts/night_watchdog.sh",
            "logs/night-shift-state.json",
            "logs/night-shift.jsonl",
            "logs/shift-summary.json",
            "NM_BUDGET_CNY",
            "NM_TICKET_RESERVE_CNY",
            "reserve",
            "Honest limitations",
        ):
            self.assertIn(expected, tools, f"Tools used section missing: {expected}")
        self.assertIn("see [Known limitation](#known-limitation)", tools)

    def test_how_to_run_has_status_recover_report_examples(self):
        text = _read()
        self.assertIn("## How to run", text)
        section = text.split("## How to run", 1)[1].split("\n## ", 1)[0]
        for command in (
            "python3 -m night_medic.cli status --db night_medic.db",
            "python3 -m night_medic.cli recover --db night_medic.db",
            "python3 -m night_medic.cli report --db night_medic.db --out reports/morning-report.md",
        ):
            self.assertIn(command, section, f"How to run missing example: {command}")
        parser = cli.build_parser()
        for argv in (
            ["status", "--db", "night_medic.db"],
            ["recover", "--db", "night_medic.db"],
            ["report", "--db", "night_medic.db", "--out", "reports/morning-report.md"],
        ):
            parser.parse_args(argv)

    def test_evidence_section_links_logs_and_reports_without_numbers(self):
        text = _read()
        self.assertIn("## Evidence", text)
        evidence = text.split("## Evidence", 1)[1].split("\n## ", 1)[0]
        for expected in (
            "logs/run.jsonl",
            "logs/night-shift.jsonl",
            "logs/night-shift-state.json",
            "logs/shift-summary.json",
            "reports/morning-report.md",
            "reports/morning-report.json",
        ):
            self.assertIn(
                f"]({expected})",
                evidence,
                f"Evidence section missing link: {expected}",
            )

    def test_gate_limitation_stays_honest(self):
        text = _read()
        limitation = text.split("## Known limitation", 1)[1]
        self.assertIn("not yet a closed loop", limitation)
        self.assertIn("fix branch", limitation)
    
    def test_demo_walkthrough_has_commands_outputs_and_existing_files(self):
        text = _read()
        self.assertIn("## Demo", text)
        demo = text.split("## Demo", 1)[1].split("\n## ", 1)[0]
        for command in (
            "python3 -m night_medic.cli scout",
            "--fixture fixtures/issues.json",
            "python3 -m night_medic.cli run-one",
            "bash scripts/kill9_drill.sh",
            "python3 -m night_medic.cli report",
        ):
            self.assertIn(command, demo, f"demo missing command: {command}")
        for expected in (
            "scouted 1 issue(s) from fixture, added 1 new ticket(s)",
            "ticket NM-1 fixed and merged from fix/NM-1",
            "DRILL PASS",
            "# Night Medic morning report",
        ):
            self.assertIn(expected, demo, f"demo missing expected output: {expected}")
        for rel in (
            "scripts/kill9_drill.sh",
            "fixtures/issues.json",
            "sample_target/calc.py",
        ):
            self.assertTrue((ROOT / rel).is_file(), f"demo references missing file: {rel}")
        parser = cli.build_parser()
        tmp = tempfile.gettempdir()
        for argv in (
            ["scout", "--db", "x.db", "--repo", ".", "--fixture", "fixtures/issues.json"],
            ["run-one", "--db", "x.db", "--repo", ".", "--tirion-cmd", f"{tmp}/fake.sh"],
            ["report", "--db", "x.db", "--out", f"{tmp}/report.md"],
        ):
            parser.parse_args(argv)


class SampleTargetReadmeTests(unittest.TestCase):
    def test_sample_target_readme_documents_purpose_history_and_tests(self):
        path = ROOT / "sample_target" / "README.md"
        self.assertTrue(path.is_file(), "sample_target/README.md is missing")
        text = path.read_text(encoding="utf-8")
        self.assertIn("demo target", text)
        self.assertIn("NM-1", text)
        self.assertIn("NM-2", text)
        self.assertIn(
            "python3 -m unittest discover -s sample_target -p 'test_*.py'", text
        )


class ContributionAndIssueTemplateTests(unittest.TestCase):
    def test_contributing_documents_setup_tests_and_tickets(self):
        path = ROOT / "CONTRIBUTING.md"
        self.assertTrue(path.is_file(), "CONTRIBUTING.md is missing")
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Development setup", text)
        self.assertIn("## Test commands", text)
        self.assertIn(
            "python3 -m unittest discover -s tests -p 'test_*.py'", text
        )
        self.assertIn("## Ticket conventions", text)
        self.assertIn("fix/<id>", text)

    def test_contributing_quickstart_documents_test_and_drill(self):
        text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        self.assertIn("## Quickstart verification", text)
        quickstart = text.split("## Quickstart verification", 1)[1].split("\n## ", 1)[0]
        self.assertIn(
            "python3 -m unittest discover -s tests -p 'test_*.py'", quickstart
        )
        self.assertIn("bash scripts/kill9_drill.sh", quickstart)

    def test_issue_templates_exist_and_have_required_sections(self):
        template_dir = ROOT / ".github" / "ISSUE_TEMPLATE"
        bug = template_dir / "bug_report.md"
        feature = template_dir / "feature_request.md"
        self.assertTrue(bug.is_file(), "bug_report.md template is missing")
        self.assertTrue(
            feature.is_file(), "feature_request.md template is missing"
        )
        bug_text = bug.read_text(encoding="utf-8")
        self.assertIn("name: Bug report", bug_text)
        self.assertIn("## Steps to reproduce", bug_text)
        feature_text = feature.read_text(encoding="utf-8")
        self.assertIn("name: Feature request", feature_text)
        self.assertIn("## Proposed solution", feature_text)


class ChangelogTests(unittest.TestCase):
    def _read(self):
        path = ROOT / "CHANGELOG.md"
        self.assertTrue(path.is_file(), "CHANGELOG.md is missing")
        return path.read_text(encoding="utf-8")

    def test_changelog_is_keep_a_changelog_format(self):
        text = self._read()
        self.assertTrue(text.startswith("# Changelog\n"))
        self.assertIn("Keep a Changelog", text)
        self.assertIn("## [Unreleased]", text)
        versions = re.findall(r"^## \[([^\]]+)\](?: - (\d{4}-\d{2}-\d{2}))?$", text, re.M)
        self.assertIn(("Unreleased", ""), versions)
        released = [v for v in versions if v[0] != "Unreleased"]
        self.assertTrue(released, "changelog has no released version")
        for _, date in released:
            self.assertRegex(date, r"^\d{4}-\d{2}-\d{2}$")
        sections = set(re.findall(r"^### (\w+)$", text, re.M))
        self.assertTrue(sections & {"Added", "Changed", "Fixed", "Removed"})
        self.assertTrue(sections <= {"Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"})

    def test_changelog_seeded_from_git_history(self):
        text = self._read().lower()
        for milestone in (
            "initial remediation loop",
            "omega dispatch",
            "budget fuse",
            "kill-9",
            "night pool",
        ):
            self.assertIn(milestone, text, f"changelog missing milestone: {milestone}")


class CliDocstringTests(unittest.TestCase):
    def test_public_cli_functions_have_accurate_docstrings(self):
        for name in (
            "log_event", "cmd_scout", "cmd_recover", "cmd_retry_failed",
            "cmd_status", "cmd_list", "cmd_stale", "cmd_run_one",
            "cmd_report", "cmd_export", "cmd_vacuum", "cmd_import",
            "build_parser", "main",
        ):
            doc = getattr(cli, name).__doc__ or ""
            doc = doc.strip()
            self.assertTrue(doc, f"cli.{name} lacks a docstring")
            self.assertIn("Arguments:", doc, f"cli.{name} should describe its args")
            self.assertIn("return", doc.lower(),
                          f"cli.{name} should describe its return")
            self.assertNotIn("\n\n", doc,
                             f"cli.{name} docstring should be one paragraph")

    def test_doctor_record_has_docstring(self):
        tree = ast.parse(inspect.getsource(cli.cmd_doctor))
        records = [node for node in ast.walk(tree)
                   if isinstance(node, ast.FunctionDef) and node.name == "record"]
        self.assertEqual(len(records), 1, "cmd_doctor should define record")
        doc = (ast.get_docstring(records[0]) or "").strip()
        self.assertTrue(doc, "cmd_doctor.record lacks a docstring")
        self.assertIn("Arguments:", doc)
        self.assertIn("return", doc.lower())
        self.assertNotIn("\n\n", doc,
                         "cmd_doctor.record docstring should be one paragraph")


class GatekeeperDocstringTests(unittest.TestCase):
    def test_public_gatekeeper_functions_have_accurate_docstrings(self):
        for name in ("default_base_branch", "merge_to_main"):
            doc = getattr(gatekeeper, name).__doc__ or ""
            doc = doc.strip()
            self.assertTrue(doc, f"gatekeeper.{name} lacks a docstring")
            self.assertIn("Arguments:", doc,
                          f"gatekeeper.{name} should describe its args")
            self.assertIn("return", doc.lower(),
                          f"gatekeeper.{name} should describe its return")
            self.assertNotIn("\n\n", doc,
                             f"gatekeeper.{name} docstring should be one paragraph")

    def test_emit_nested_function_has_docstring(self):
        tree = ast.parse(inspect.getsource(gatekeeper.gate_and_merge))
        emits = [node for node in ast.walk(tree)
                 if isinstance(node, ast.FunctionDef) and node.name == "emit"]
        self.assertEqual(len(emits), 1, "gate_and_merge should define emit")
        doc = (ast.get_docstring(emits[0]) or "").strip()
        self.assertTrue(doc, "gate_and_merge.emit lacks a docstring")
        self.assertIn("Arguments:", doc)
        self.assertIn("return", doc.lower())
        self.assertNotIn("\n\n", doc,
                         "gate_and_merge.emit docstring should be one paragraph")


class FixerDocstringTests(unittest.TestCase):
    def test_public_fixer_functions_have_accurate_docstrings(self):
        for name in (
            "run", "git", "branch_name", "build_prompt", "invoke_agent",
        ):
            doc = (getattr(fixer, name).__doc__ or "").strip()
            self.assertTrue(doc, f"fixer.{name} lacks a docstring")
            self.assertIn("Arguments:", doc,
                          f"fixer.{name} should describe its args")
            self.assertIn("return", doc.lower(),
                          f"fixer.{name} should describe its return")
            self.assertNotIn("\n\n", doc,
                             f"fixer.{name} docstring should be one paragraph")

    def test_nested_emit_and_fail_have_docstrings(self):
        tree = ast.parse(inspect.getsource(fixer.fix_next))
        nested = {node.name: node for node in ast.walk(tree)
                  if isinstance(node, ast.FunctionDef)
                  and node.name in ("emit", "fail")}
        for name in ("emit", "fail"):
            self.assertIn(name, nested, f"fix_next should define {name}")
            doc = (ast.get_docstring(nested[name]) or "").strip()
            self.assertTrue(doc, f"fix_next.{name} lacks a docstring")
            self.assertIn("Arguments:", doc)
            self.assertIn("return", doc.lower())
            self.assertNotIn("\n\n", doc,
                             f"fix_next.{name} docstring should be one paragraph")


class LedgerDocstringTests(unittest.TestCase):
    def test_public_ledger_functions_have_accurate_docstrings(self):
        for name in ("mark_done", "mark_failed", "list_tickets"):
            doc = (getattr(ledger, name).__doc__ or "").strip()
            self.assertTrue(doc, f"ledger.{name} lacks a docstring")
            self.assertIn("Arguments:", doc,
                          f"ledger.{name} should describe its args")
            self.assertIn("return", doc.lower(),
                          f"ledger.{name} should describe its return")
            self.assertNotIn("\n\n", doc,
                             f"ledger.{name} docstring should be one paragraph")


class BudgetDocstringTests(unittest.TestCase):
    def test_public_budget_function_has_accurate_docstring(self):
        doc = (budget.spent_cny.__doc__ or "").strip()
        self.assertTrue(doc, "budget.spent_cny lacks a docstring")
        self.assertIn("Arguments:", doc,
                      "budget.spent_cny should describe its args")
        self.assertIn("return", doc.lower(),
                      "budget.spent_cny should describe its return")
        self.assertIn("raises", doc.lower(),
                      "budget.spent_cny should describe its failure modes")
        self.assertNotIn("\n\n", doc,
                         "budget.spent_cny docstring should be one paragraph")


class SampleTargetCalcDocstringTests(unittest.TestCase):
    def test_safe_divide_has_accurate_docstring(self):
        doc = (safe_divide.__doc__ or "").strip()
        self.assertTrue(doc, "calc.safe_divide lacks a docstring")
        self.assertIn("Arguments:", doc,
                      "calc.safe_divide should describe its args")
        self.assertIn("return", doc.lower(),
                      "calc.safe_divide should describe its return")
        self.assertNotIn("\n\n", doc,
                         "calc.safe_divide docstring should be one paragraph")


class SonarProjectPropertiesTests(unittest.TestCase):
    def _properties(self):
        path = ROOT / "sonar-project.properties"
        self.assertTrue(path.is_file(), "sonar-project.properties is missing")
        props = {}
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith("!"):
                continue
            self.assertIn("=", line, f"invalid properties line: {raw!r}")
            key, value = line.split("=", 1)
            self.assertTrue(key.strip(), f"empty property key: {raw!r}")
            self.assertNotIn(key.strip(), props, f"duplicate key: {key.strip()}")
            props[key.strip()] = value.strip()
        return props

    def test_properties_file_parses_and_has_required_settings(self):
        props = self._properties()
        self.assertEqual(props["sonar.projectKey"], "foldedvoid_night-medic")
        self.assertEqual(props["sonar.organization"], "foldedvoid")
        self.assertEqual(props["sonar.projectName"], "night-medic")
        self.assertEqual(props["sonar.sources"], "night_medic,sample_target")
        self.assertEqual(props["sonar.tests"], "tests")
        self.assertEqual(
            props["sonar.python.coverage.reportPaths"], "coverage.xml"
        )
        self.assertEqual(props["sonar.sourceEncoding"], "UTF-8")

    def test_exclusions_cover_fixtures_reports_and_agent(self):
        props = self._properties()
        exclusions = {
            item.strip()
            for item in props["sonar.exclusions"].split(",")
            if item.strip()
        }
        for pattern in ("fixtures/**", "reports/**", "omega-agent/**"):
            self.assertIn(pattern, exclusions)

    def test_python_version_is_pinned(self):
        props = self._properties()
        self.assertEqual(props["sonar.python.version"], "3.12")


if __name__ == "__main__":
    unittest.main()
