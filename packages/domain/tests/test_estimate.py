from decimal import Decimal

import pytest

from relay_domain.estimate import EstimatedTask, spread


def amounts(*values: str) -> list[Decimal]:
    return [Decimal(value) for value in values]


def test_five_amounts_give_the_second_and_fourth() -> None:
    assert spread(amounts("1.20", "0.10", "0.50", "0.40", "0.20")) == (
        Decimal("0.20"),
        Decimal("0.50"),
    )


def test_a_quartile_between_two_amounts_is_interpolated() -> None:
    low, high = spread(amounts("0.10", "0.20", "0.30", "0.40", "0.50", "0.60"))
    assert (low, high) == (Decimal("0.225"), Decimal("0.475"))


def test_equal_amounts_are_a_single_point() -> None:
    assert spread(amounts("0.30", "0.30", "0.30", "0.30", "0.30")) == (
        Decimal("0.30"),
        Decimal("0.30"),
    )


@pytest.mark.parametrize(("low", "high"), [("0.50", "0.10"), ("0.10", None), (None, "0.10")])
def test_a_range_has_both_ends_in_order(low: str | None, high: str | None) -> None:
    with pytest.raises(ValueError, match=r"range|low end"):
        EstimatedTask(
            id="api",
            kind="code",
            tier="standard",
            budget_usd="1.00",
            history=5,
            low_usd=low,
            high_usd=high,
        )
