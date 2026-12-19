"""
Money helpers: exact rupee/paise arithmetic.

Amounts arrive as floats (JSON, Supabase numerics) and are returned as floats,
because that is what the API contract carries. In between, the arithmetic runs
in Decimal so a value like 5.10 never turns into 509.99999 paise.

Rounding is half-up to the paisa, the way people expect a bill to round
(12.475 -> 12.48). Python's round() on floats does not do that reliably.
"""
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

PAISA = Decimal("0.01")


def dec(value: Any) -> Decimal:
    """
    A Decimal for a money value. Floats go through str() so 5.1 becomes
    Decimal("5.1"), not 5.0999999999999996447286321199499070644378662109375.
    None counts as zero.
    """
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def quantize(value: Any) -> Decimal:
    """Round to the paisa, half-up, keeping it a Decimal."""
    return dec(value).quantize(PAISA, rounding=ROUND_HALF_UP)


def money(value: Any) -> float:
    """Round to the paisa, half-up, and return a float for the API."""
    return float(quantize(value))


def to_paise(amount: Any) -> int:
    """
    Rupees to whole paise, as Razorpay wants them. Never truncates:
    int(5.10 * 100) is 509, to_paise(5.10) is 510.
    """
    return int(quantize(amount) * 100)
