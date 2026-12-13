import unittest
from orders import add_item, order_total, item_count


class TestOrders(unittest.TestCase):
    def test_add_item(self):
        cart = add_item({"sku": "A", "price": 5, "qty": 1}, [])
        self.assertEqual(len(cart), 1)

    def test_carts_are_independent(self):
        first = add_item({"sku": "A", "price": 5, "qty": 1})
        second = add_item({"sku": "B", "price": 7, "qty": 1})
        self.assertEqual(len(second), 1)

    def test_total(self):
        items = [{"price": 10, "qty": 2}, {"price": 5, "qty": 1}]
        self.assertEqual(order_total(items), 25.0)

    def test_empty_total(self):
        self.assertEqual(order_total([]), 0.0)

    def test_count(self):
        self.assertEqual(item_count([{"qty": 2}, {"qty": 3}]), 5)
