"""Money as integer minor units (cents). No floats in the money path — ever.

Reward/interchange math uses basis points with round-DOWN (issuer-favorable,
per DESIGN.md A3/A7). 1 bps = 1/10_000.
"""
from __future__ import annotations

Cents = int


def cents(dollars: int, c: int = 0) -> Cents:
    """Construct an amount from whole dollars + cents. cents(12, 34) == 1234."""
    if dollars < 0 or c < 0 or c > 99:
        raise ValueError("use non-negative dollars and 0<=cents<=99")
    return dollars * 100 + c


def bps_of(amount: Cents, bps: int) -> Cents:
    """basis points of an amount, rounded down. bps_of(10_000, 175) == 175."""
    if amount < 0 or bps < 0:
        raise ValueError("amount and bps must be non-negative")
    return (amount * bps) // 10_000


def fmt(amount: Cents) -> str:
    sign = "-" if amount < 0 else ""
    a = abs(amount)
    return f"{sign}${a // 100:,}.{a % 100:02d}"
