"""pyproject.toml pins reproducible ruff and coverage configuration."""
import re
import unittest
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python 3.9/3.10: parse the needed values as text
    tomllib = None

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
README = ROOT / "README.md"


def _load():
    text = PYPROJECT.read_text(encoding="utf-8")
    if tomllib is not None:
        return tomllib.loads(text)
    data = {"tool": {}}
    select = re.search(r"^select\s*=\s*\[([^\]]*)\]", text, re.M)
    if select:
        rules = re.findall(r'"([^"]+)"', select.group(1))
        data["tool"]["ruff"] = {"lint": {"select": rules}}
    if "[tool.coverage.run]" in text:
        data["tool"].setdefault("coverage", {})["run"] = {"source": ["night_medic"]}
    if "[tool.coverage.report]" in text:
        data["tool"].setdefault("coverage", {})["report"] = {
            "show_missing": "show_missing = true" in text
        }
    return data


class PyprojectToolConfigTests(unittest.TestCase):
    def _data(self):
        self.assertTrue(PYPROJECT.is_file(), "pyproject.toml is missing")
        return _load()

    def test_ruff_selects_scan_rule_families(self):
        data = self._data()
        ruff = data.get("tool", {}).get("ruff", {})
        self.assertIn("ruff", data.get("tool", {}))
        self.assertTrue(ruff, "pyproject lacks [tool.ruff]")
        lint = ruff.get("lint", {})
        self.assertTrue(lint, "pyproject lacks [tool.ruff.lint]")
        self.assertEqual(
            lint.get("select"),
            ["E", "F", "W", "B", "C90", "SIM", "UP", "S", "RUF"],
        )

    def test_coverage_config_sections_exist(self):
        data = self._data()
        coverage = data.get("tool", {}).get("coverage", {})
        self.assertIn("run", coverage, "pyproject lacks [tool.coverage.run]")
        self.assertIn("report", coverage, "pyproject lacks [tool.coverage.report]")
        self.assertIn("night_medic", coverage["run"].get("source", []))
        self.assertTrue(coverage["report"].get("show_missing"))

    def test_readme_documents_lint_command(self):
        text = README.read_text(encoding="utf-8")
        self.assertIn("ruff check .", text)
        self.assertIn("pyproject.toml", text)


if __name__ == "__main__":
    unittest.main()
