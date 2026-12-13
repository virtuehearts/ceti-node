import unittest
from pricing import apply_discount, bulk_price, with_tax


class TestPricing(unittest.TestCase):
    def test_discount(self):
        self.assertEqual(apply_discount(100, 10), 90.0)

    def test_discount_invalid_percent_raises(self):
        with self.assertRaises(ValueError):
            apply_discount(100, 150)

    def test_bulk_tier_boundary(self):
        self.assertEqual(bulk_price(10, 10), 90.0)

    def test_tax(self):
        self.assertEqual(with_tax(100), 113.0)
