import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from calc import add_item, safe_divide, total


class CalcTests(unittest.TestCase):
    def test_add_item_with_explicit_list(self):
        items = [1]
        self.assertEqual(add_item(2, items), [1, 2])

    def test_add_item_with_default_list(self):
        self.assertEqual(add_item(3), [3])

    def test_add_item_default_lists_are_not_shared(self):
        first = add_item(1)
        second = add_item(2)
        self.assertIsNot(first, second)
        self.assertEqual(first, [1])
        self.assertEqual(second, [2])

    def test_add_item_returns_same_list_object(self):
        items = [1]
        result = add_item(2, items)
        self.assertIs(result, items)
        self.assertEqual(items, [1, 2])

    def test_total(self):
        self.assertEqual(total([1, 2, 3]), 6)

    def test_total_empty(self):
        self.assertEqual(total([]), 0)

    def test_total_generator(self):
        self.assertEqual(total(x for x in range(4)), 6)
        self.assertEqual(total(iter([])), 0)

    def test_safe_divide(self):
        self.assertEqual(safe_divide(6, 2), 3)

    def test_safe_divide_by_zero(self):
        self.assertIsNone(safe_divide(1, 0))
        self.assertIsNone(safe_divide(0, 0))
        self.assertIsNone(safe_divide(1.5, 0.0))


if __name__ == "__main__":
    unittest.main()
