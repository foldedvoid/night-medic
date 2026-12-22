"""Tests for the ``python3 -m sample_target`` demo entry point."""
import contextlib
import io
import runpy
import unittest


EXPECTED_OUTPUT = (
    "calc.add_item: [10]\n"
    "calc.total: 12\n"
    "calc.safe_divide(6, 2): 3.0\n"
    "calc.safe_divide(1, 0): None\n"
    "stats.mean: 2.4\n"
    "stats.median: 2.5\n"
    "stats.mode: 2\n"
)


class SampleTargetMainTests(unittest.TestCase):
    def test_module_entry_point_prints_demo_output(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            runpy.run_module("sample_target", run_name="__main__")
        self.assertEqual(out.getvalue(), EXPECTED_OUTPUT)


if __name__ == "__main__":
    unittest.main()
