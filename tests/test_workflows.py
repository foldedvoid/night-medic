"""CI workflow: unit tests run in a standalone job independent of Sonar secrets."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "sonar.yml"


def _read():
    return WORKFLOW.read_text(encoding="utf-8")


def _job_block(name):
    text = _read()
    marker = f"\n  {name}:\n"
    if marker not in text:
        return ""
    block = text.split(marker, 1)[1]
    # Stop at the next top-level job key (two-space indent) if any.
    lines = []
    for line in block.splitlines():
        if line.startswith("  ") and not line.startswith("    ") and line.strip():
            break
        lines.append(line)
    return "\n".join(lines)


class WorkflowTestsTests(unittest.TestCase):
    def test_workflow_triggers_on_push_and_pull_request(self):
        text = _read()
        self.assertIn("push:", text)
        self.assertIn("pull_request:", text)

    def test_tests_job_runs_unittest_suites(self):
        block = _job_block("tests")
        self.assertTrue(block, "tests job is missing from the workflow")
        self.assertIn("unittest discover", block)
        self.assertIn("discover -s tests -p 'test_*.py'", block)
        self.assertIn("discover -s sample_target -p 'test_*.py'", block)

    def test_tests_job_uses_pip_cache(self):
        block = _job_block("tests")
        self.assertIn("setup-python", block)
        self.assertIn("cache: pip", block)

    def test_tests_job_does_not_need_sonar_secrets(self):
        block = _job_block("tests")
        self.assertNotIn("secrets.", block)
        self.assertNotIn("SONAR_TOKEN", block)

    def test_sonar_job_is_unchanged(self):
        block = _job_block("sonar")
        self.assertIn("name: SonarCloud scan", block)
        self.assertIn("SonarSource/sonarqube-scan-action@v5", block)
        self.assertIn("SONAR_TOKEN: ${{ secrets.SONAR_TOKEN }}", block)
        self.assertIn("coverage run -m unittest discover -s tests", block)


if __name__ == "__main__":
    unittest.main()
