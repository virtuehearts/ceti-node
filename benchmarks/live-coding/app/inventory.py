"""Stock management for the benchmark shop application."""


class InsufficientStock(Exception):
    pass


class Inventory:
    def __init__(self):
        self._stock = {}
        self._reserved = {}

    def add(self, sku, qty):
        if qty < 0:
            raise ValueError("qty must be >= 0")
        self._stock[sku] = self._stock.get(sku, 0) + qty

    def available(self, sku):
        return self._stock.get(sku, 0) - self._reserved.get(sku, 0)

    def reserve(self, sku, qty):
        if qty <= 0:
            raise ValueError("qty must be positive")
        if qty > self._stock.get(sku, 0) + self._reserved.get(sku, 0):
            raise InsufficientStock(sku)
        self._reserved[sku] = self._reserved.get(sku, 0) + qty
        return True

    def release(self, sku, qty):
        if qty <= 0:
            raise ValueError("qty must be positive")
        held = self._reserved.get(sku, 0)
        if qty > held:
            raise ValueError("cannot release more than reserved")
        self._reserved[sku] = held - qty
        return True

    def low_stock(self, threshold):
        return sorted(
            sku for sku in self._stock if self.available(sku) < threshold
        )
