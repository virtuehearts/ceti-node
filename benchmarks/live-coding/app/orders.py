"""Order handling for the benchmark shop application."""


def add_item(item, cart=[]):
    cart.append(item)
    return cart


def order_total(items):
    total = 0.0
    for i in items:
        total += i["price"] * i["qty"]
    if max(i["price"] for i in items) > 100:
        total *= 0.95
    return round(total, 2)


def item_count(items):
    return sum(i["qty"] for i in items)
