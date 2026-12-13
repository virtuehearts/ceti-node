import unittest
from inventory import Inventory, InsufficientStock


class TestInventory(unittest.TestCase):
    def test_add_and_available(self):
        inv = Inventory()
        inv.add("A", 10)
        self.assertEqual(inv.available("A"), 10)

    def test_reserve_within_stock(self):
        inv = Inventory()
        inv.add("A", 10)
        self.assertTrue(inv.reserve("A", 4))
        self.assertEqual(inv.available("A"), 6)

    def test_reserve_more_than_available_fails(self):
        inv = Inventory()
        inv.add("A", 5)
        inv.reserve("A", 5)
        with self.assertRaises(InsufficientStock):
            inv.reserve("A", 1)

    def test_low_stock(self):
        inv = Inventory()
        inv.add("A", 3)
        inv.add("B", 20)
        self.assertEqual(inv.low_stock(5), ["A"])
