"""Money as exact decimals at the boundary and integer nanodollars inside."""

import re
from decimal import ROUND_CEILING, Decimal, localcontext
from typing import Annotated

from pydantic import BeforeValidator, PlainSerializer, WithJsonSchema

NANOS_PER_USD = 1_000_000_000
_PATTERN = r"^[0-9]{1,9}(\.[0-9]{1,9})?$"
_LIMIT = Decimal(NANOS_PER_USD)


def _parse(value: object) -> Decimal:
    if isinstance(value, str):
        if not re.fullmatch(_PATTERN, value):
            raise ValueError('money is a plain decimal string such as "4.00"')
        return Decimal(value)
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0 or value >= _LIMIT:
            raise ValueError("money is finite, non-negative, and below a billion dollars")
        if value.as_tuple().exponent < -9:  # type: ignore[operator]
            raise ValueError("money is no finer than a nanodollar")
        return value
    raise ValueError("money is a decimal string, never a float or an integer")


def format_usd(amount: Decimal) -> str:
    """One spelling per amount: at least two decimal places, no other trailing zeros."""
    text = format(amount, "f")
    whole, _, fraction = text.partition(".")
    fraction = fraction.rstrip("0").ljust(2, "0")
    return f"{whole}.{fraction}"


Usd = Annotated[
    Decimal,
    BeforeValidator(_parse),
    PlainSerializer(format_usd, return_type=str),
    WithJsonSchema({"type": "string", "pattern": _PATTERN}),
]


def to_nanos(amount: Decimal) -> int:
    """Convert an amount that is already a whole number of nanodollars."""
    with localcontext() as context:
        context.prec = 200
        scaled = amount * NANOS_PER_USD
        if scaled != scaled.to_integral_value():
            raise ValueError(f"{amount} is finer than a nanodollar")
        return int(scaled)


def ceil_nanos(amount: Decimal) -> int:
    """Round up to a whole nanodollar, the direction every reservation rounds."""
    with localcontext() as context:
        context.prec = 200
        return int((amount * NANOS_PER_USD).to_integral_value(rounding=ROUND_CEILING))


def from_nanos(nanos: int) -> Decimal:
    return Decimal(nanos).scaleb(-9)
