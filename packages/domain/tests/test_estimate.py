from decimal import Decimal

import pytest

from relay_domain.estimate import EstimatedTask, EstimateRecord, spread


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


def record(**changes: object) -> dict[str, object]:
    task = {"id": "api", "kind": "code", "tier": "standard", "budget_usd": "1.00", "history": 0}
    return {
        "schema_version": "1.0",
        "commit": "a" * 40,
        "acceptance_sha256": "b" * 64,
        "manifest_sha256": "c" * 64,
        "min_history": 5,
        "runs_read": 0,
        "as_of": "2026-12-12",
        "tasks": [task | {"pass_chance": 0.7}],
        "advice": {
            "model": "jev-1.14.0",
            "wording_version": "1",
            "asked_at": "2026-12-12T10:00:00Z",
        },
    } | changes


def test_a_pass_chance_comes_with_its_source_and_never_with_a_reason_for_none() -> None:
    assert EstimateRecord.model_validate(record()).tasks[0].pass_chance == 0.7
    with pytest.raises(ValueError, match="source"):
        EstimateRecord.model_validate(record(advice=None))
    with pytest.raises(ValueError, match="not both"):
        EstimateRecord.model_validate(record(advice_note="not asked"))


@pytest.mark.parametrize("chance", [-0.1, 1.5])
def test_a_pass_chance_is_a_probability(chance: float) -> None:
    task = {"id": "api", "kind": "code", "tier": "s", "budget_usd": "1.00", "history": 0}
    with pytest.raises(ValueError, match="pass_chance"):
        EstimatedTask.model_validate(task | {"pass_chance": chance})
