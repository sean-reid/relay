"""Money as exact decimals at the boundary and integer nanodollars inside."""

import re
from decimal import ROUND_CEILING, Decimal
from typing import Annotated

from pydantic import BeforeValidator, PlainSerializer, WithJsonSchema

NANOS_PER_USD = 1_000_000_000
_QUANTUM = Decimal("1e-9")
_PATTERN = r"^\d{1,9}(\.\d{1,9})?$"


def _parse(value: object) -> Decimal:
    if isinstance(value, str):
        if not re.fullmatch(_PATTERN, value):
            raise ValueError('money is a plain decimal string such as "4.00"')
        return Decimal(value)
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0 or value != value.quantize(_QUANTUM):
            raise ValueError("money is finite, non-negative, and no finer than a nanodollar")
        return value
    raise ValueError("money is a decimal string, never a float or an integer")


Usd = Annotated[
    Decimal,
    BeforeValidator(_parse),
    PlainSerializer(lambda amount: format(amount, "f"), return_type=str),
    WithJsonSchema({"type": "string", "pattern": _PATTERN}),
]


def to_nanos(amount: Decimal) -> int:
    """Convert an amount that is already a whole number of nanodollars."""
    scaled = amount * NANOS_PER_USD
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{amount} is finer than a nanodollar")
    return int(scaled)


def ceil_nanos(amount: Decimal) -> int:
    """Round up to a whole nanodollar, the direction every reservation rounds."""
    return int((amount * NANOS_PER_USD).to_integral_value(rounding=ROUND_CEILING))


def from_nanos(nanos: int) -> Decimal:
    return Decimal(nanos) / NANOS_PER_USD
