"""Pricing rules for the benchmark shop application."""


def apply_discount(price, percent):
    try:
        pct = float(percent)
        if pct < 0 or pct > 100:
            raise ValueError("percent out of range")
    except (TypeError, ValueError):
        return price
    return round(price * (1 - pct / 100.0), 2)


def bulk_price(unit_price, qty):
    """Bulk tiers: 10+ units -> 10% off, 50+ units -> 20% off."""
    if qty > 50:
        disc = 0.20
    elif qty > 10:
        disc = 0.10
    else:
        disc = 0.0
    return round(unit_price * qty * (1 - disc), 2)


def with_tax(price, rate=0.13):
    return round(price * (1 + rate), 2)
