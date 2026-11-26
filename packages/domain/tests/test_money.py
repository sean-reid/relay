from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from relay_domain.money import Usd, ceil_nanos, from_nanos, to_nanos


class Price(BaseModel):
    amount: Usd


def test_decimal_string_round_trips_with_its_scale() -> None:
    price = Price.model_validate({"amount": "20.00"})
    assert price.amount == Decimal("20.00")
    assert price.model_dump(mode="json") == {"amount": "20.00"}


@pytest.mark.parametrize("bad", [20.0, 20, True, "-1", "1e3", " 1", "1.0000000001", "NaN", ""])
def test_rejects_anything_but_a_plain_decimal_string(bad: object) -> None:
    with pytest.raises(ValidationError):
        Price.model_validate({"amount": bad})


def test_nanodollar_conversion_is_exact() -> None:
    assert to_nanos(Decimal("0.000000001")) == 1
    assert to_nanos(Decimal("16.00")) == 16_000_000_000
    assert from_nanos(16_000_000_000) == Decimal("16")
    with pytest.raises(ValueError, match="finer"):
        to_nanos(Decimal("0.0000000001"))


def test_reservations_round_up() -> None:
    assert ceil_nanos(Decimal("0.0000000001")) == 1
    assert ceil_nanos(Decimal("0.000000001")) == 1
    assert ceil_nanos(Decimal("0")) == 0
