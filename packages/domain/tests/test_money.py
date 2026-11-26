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


@pytest.mark.parametrize(
    "bad",
    [
        20.0,
        20,
        True,
        "-1",
        "1e3",
        " 1",
        "1.0000000001",
        "NaN",
        "",
        "\u0662\u0660",
        Decimal("1e30"),
        Decimal("-1"),
        Decimal("-0"),
        Decimal("-0.00"),
        Decimal("NaN"),
        Decimal("0.0000000001"),
    ],
)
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


def test_one_amount_has_one_spelling() -> None:
    spellings = ["20", "20.0", "20.00", "20.000000000"]
    dumped = {
        Price.model_validate({"amount": s}).model_dump(mode="json")["amount"] for s in spellings
    }
    assert dumped == {"20.00"}
    assert Price(amount=Decimal("0.125")).model_dump(mode="json") == {"amount": "0.125"}


def test_long_amounts_still_round_up() -> None:
    assert ceil_nanos(Decimal("123456789012345678901234567890.0000000001")) == (
        123456789012345678901234567890 * 10**9 + 1
    )


def test_rounding_is_exact_at_any_length() -> None:
    barely_over = Decimal("1." + "0" * 198 + "1")
    assert ceil_nanos(barely_over) == 1_000_000_001
    with pytest.raises(ValueError, match="finer"):
        to_nanos(barely_over)
