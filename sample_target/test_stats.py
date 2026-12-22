"""Unit tests for sample_target.stats and the __main__ demo."""

import contextlib
import io
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.dirname(_HERE))
from stats import mean, median, mode  # noqa: E402 - sys.path is set up above

import sample_target.__main__ as demo  # noqa: E402 - sys.path is set up above


class StatsTests(unittest.TestCase):
    def test_mean(self):
        self.assertEqual(mean([1, 2, 3, 4]), 2.5)
        self.assertEqual(mean([5]), 5)
        self.assertEqual(mean(x for x in range(4)), 1.5)

    def test_mean_empty_raises(self):
        with self.assertRaises(ValueError):
            mean([])

    def test_median(self):
        self.assertEqual(median([3, 1, 2]), 2)
        self.assertEqual(median([1, 2, 3, 4]), 2.5)
        self.assertEqual(median([7]), 7)
        self.assertEqual(median(x for x in (4, 1, 3, 2)), 2.5)

    def test_median_empty_raises(self):
        with self.assertRaises(ValueError):
            median([])

    def test_mode(self):
        self.assertEqual(mode([1, 2, 2, 3]), 2)
        self.assertEqual(mode([4]), 4)
        self.assertEqual(mode(x for x in (1, 1, 2)), 1)

    def test_mode_tie_returns_smallest(self):
        self.assertEqual(mode([2, 2, 1, 1, 3]), 1)

    def test_mode_empty_raises(self):
        with self.assertRaises(ValueError):
            mode([])


class DemoTests(unittest.TestCase):
    def test_main_prints_results(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            demo.main()
        text = out.getvalue()
        self.assertIn("calc.total: 12", text)
        self.assertIn("stats.mean: 2.4", text)
        self.assertIn("stats.median: 2.5", text)
        self.assertIn("stats.mode: 2", text)


if __name__ == "__main__":
    unittest.main()
