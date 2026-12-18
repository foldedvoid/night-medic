import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from calc import add_item, total


class CalcTests(unittest.TestCase):
    def test_add_item_with_explicit_list(self):
        items = [1]
        self.assertEqual(add_item(2, items), [1, 2])

    def test_add_item_with_default_list(self):
        self.assertEqual(add_item(3), [3])

    def test_total(self):
        self.assertEqual(total([1, 2, 3]), 6)


if __name__ == "__main__":
    unittest.main()
