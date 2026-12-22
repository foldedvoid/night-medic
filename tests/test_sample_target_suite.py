"""Run sample_target's test_*.py files as part of the main tests/ discovery.

``sample_target/`` is a separate test root, so ``unittest discover -s tests``
does not reach it on its own. Loading its suite here keeps the documented
main test command covering both sample_target/stats.py and calc.py.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_TARGET = ROOT / "sample_target"


class SampleTargetSuiteTests(unittest.TestCase):
    def test_sample_target_suite_runs_and_passes(self):
        loader = unittest.TestLoader()
        suite = loader.discover(str(SAMPLE_TARGET), pattern="test_*.py")
        self.assertGreater(suite.countTestCases(), 0)
        result = unittest.TestResult()
        saved_path = list(sys.path)
        try:
            suite.run(result)
        finally:
            sys.path[:] = saved_path
        self.assertEqual(result.errors, [])
        self.assertEqual(result.failures, [])
        self.assertGreater(result.testsRun, 0)


if __name__ == "__main__":
    unittest.main()
