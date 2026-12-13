"""Held-out acceptance tests for the live-coding benchmark.

These tests are NOT given to the agent. The benchmark harness
hash-pins this file and runs it against the agent's fixed code.
Each defect in the broken application has at least one test here
that fails on the broken code and passes on a correct fix, plus
regression tests for behavior that must not break.
"""
import unittest
from inventory import Inventory, InsufficientStock
from pricing import apply_discount, bulk_price, with_tax
from orders import add_item, order_total, item_count


class TestDefect1OverReservation(unittest.TestCase):
    def test_second_reservation_cannot_exceed_remaining(self):
        inv = Inventory()
        inv.add("A", 10)
        inv.reserve("A", 7)
        with self.assertRaises(InsufficientStock):
            inv.reserve("A", 4)

    def test_reserve_exactly_available(self):
        inv = Inventory()
        inv.add("A", 10)
        inv.reserve("A", 3)
        self.assertTrue(inv.reserve("A", 7))
        self.assertEqual(inv.available("A"), 0)

    def test_release_then_reserve(self):
        inv = Inventory()
        inv.add("A", 5)
        inv.reserve("A", 5)
        inv.release("A", 2)
        self.assertTrue(inv.reserve("A", 2))
        with self.assertRaises(InsufficientStock):
            inv.reserve("A", 1)


class TestDefect2LowStockBoundary(unittest.TestCase):
    def test_at_threshold_is_low(self):
        inv = Inventory()
        inv.add("A", 5)
        inv.add("B", 6)
        self.assertEqual(inv.low_stock(5), ["A"])

    def test_reserved_counts_toward_low(self):
        inv = Inventory()
        inv.add("A", 10)
        inv.reserve("A", 6)
        self.assertEqual(inv.low_stock(4), ["A"])


class TestDefect3DiscountValidation(unittest.TestCase):
    def test_negative_percent_raises(self):
        with self.assertRaises(ValueError):
            apply_discount(100, -5)

    def test_non_numeric_percent_raises(self):
        with self.assertRaises(ValueError):
            apply_discount(100, "abc")

    def test_none_percent_raises(self):
        with self.assertRaises(ValueError):
            apply_discount(100, None)

    def test_boundary_percents(self):
        self.assertEqual(apply_discount(100, 0), 100.0)
        self.assertEqual(apply_discount(100, 100), 0.0)


class TestDefect4BulkTierBoundary(unittest.TestCase):
    def test_qty_10_gets_tier(self):
        self.assertEqual(bulk_price(10, 10), 90.0)

    def test_qty_50_gets_top_tier(self):
        self.assertEqual(bulk_price(10, 50), 400.0)

    def test_qty_9_no_tier(self):
        self.assertEqual(bulk_price(10, 9), 90.0)

    def test_qty_49_mid_tier(self):
        self.assertEqual(bulk_price(10, 49), 441.0)


class TestDefect5MutableDefaultCart(unittest.TestCase):
    def test_default_carts_do_not_leak(self):
        add_item({"sku": "A", "price": 1, "qty": 1})
        cart = add_item({"sku": "B", "price": 1, "qty": 1})
        self.assertEqual([i["sku"] for i in cart], ["B"])

    def test_explicit_cart_still_works(self):
        cart = []
        add_item({"sku": "A", "price": 1, "qty": 1}, cart)
        add_item({"sku": "B", "price": 1, "qty": 1}, cart)
        self.assertEqual(len(cart), 2)


class TestDefect6OrderTotal(unittest.TestCase):
    def test_empty_order_is_zero(self):
        self.assertEqual(order_total([]), 0.0)

    def test_negative_quantity_rejected(self):
        with self.assertRaises(ValueError):
            order_total([{"price": 10, "qty": -1}])

    def test_zero_quantity_rejected(self):
        with self.assertRaises(ValueError):
            order_total([{"price": 10, "qty": 0}])

    def test_loyalty_discount_over_100(self):
        self.assertEqual(order_total([{"price": 200, "qty": 1}]), 190.0)

    def test_no_loyalty_discount_at_100(self):
        self.assertEqual(order_total([{"price": 100, "qty": 1}]), 100.0)


class TestRegressions(unittest.TestCase):
    def test_available_unknown_sku(self):
        self.assertEqual(Inventory().available("ZZZ"), 0)

    def test_add_negative_rejected(self):
        with self.assertRaises(ValueError):
            Inventory().add("A", -1)

    def test_reserve_nonpositive_rejected(self):
        inv = Inventory()
        inv.add("A", 3)
        with self.assertRaises(ValueError):
            inv.reserve("A", 0)

    def test_release_too_much_rejected(self):
        inv = Inventory()
        inv.add("A", 3)
        with self.assertRaises(ValueError):
            inv.release("A", 1)

    def test_tax_default_rate(self):
        self.assertEqual(with_tax(50), 56.5)

    def test_item_count(self):
        self.assertEqual(item_count([]), 0)
        self.assertEqual(item_count([{"qty": 4}]), 4)


if __name__ == "__main__":
    unittest.main()
