"""The record of model-written wrong implementations: what it refuses and what it reads."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from relay_domain.vetting_wrong import WrongImplementation, WrongTask, tally, wrong_flags


def made(
    label: str,
    rejected: tuple[str, ...] = (),
    passed: tuple[str, ...] = (),
    diff: str | None = None,
) -> WrongImplementation:
    return WrongImplementation(
        label=label,
        claim="a missed case",
        made=True,
        rejected_by=rejected,
        passed_by=passed,
        diff=diff,
    )


def task(*implementations: WrongImplementation, guards: tuple[str, ...] = ()) -> WrongTask:
    return WrongTask(
        task="clamp",
        key="k",
        limit_usd=Decimal("0.40"),
        implementations=implementations,
        checks=tally(implementations, frozenset(guards)),
    )


def test_the_counts_come_from_the_implementations_some_check_rejected() -> None:
    found = task(made("w-1", ("b",), ("a",)), made("w-2", ("a", "b")), made("w-3", (), ("a", "b")))
    counts = {item.id: item.rejects for item in found.checks}
    assert (counts["a"].rejected, counts["a"].total, counts["a"].accepted) == (1, 2, ("w-1",))
    assert (counts["b"].rejected, counts["b"].total) == (2, 2)
    assert [item.label for item in found.read] == ["w-3"]


def test_a_guard_that_passes_a_wrong_implementation_is_not_weak_and_a_check_that_fails_now_is() -> (
    None
):
    found = task(made("w-1", ("a",), ("g",)), made("w-2", ("g",), ("a",)), guards=("g",))
    assert [item.id for item in found.weak] == ["a"]
    assert found.unproven is not None
    assert found.unproven.label == "w-2"


def test_no_check_is_unproven_while_one_that_fails_now_rejects_every_wrong_implementation() -> None:
    found = task(made("w-1", ("a",), ("g",)), guards=("g",))
    assert found.weak == ()
    assert found.unproven is None


def test_an_implementation_every_check_passed_is_read_and_reads_nothing_against_a_check() -> None:
    found = task(made("w-1", (), ("a",), diff="/work/w-1.diff"))
    assert found.checks == ()
    assert found.weak == ()
    assert wrong_flags(found) == [
        "task clamp: w-1 (a missed case) passed every check: read it, diff at /work/w-1.diff"
    ]


def test_a_count_that_does_not_match_the_attempts_is_refused() -> None:
    implementations = (made("w-1", ("a",)),)
    wrong = tally((made("w-1", ("a",)), made("w-2", ("a",))), frozenset())
    with pytest.raises(ValidationError, match="do not match"):
        WrongTask(
            task="clamp",
            key="k",
            limit_usd=Decimal("0.40"),
            implementations=implementations,
            checks=wrong,
        )


def test_an_implementation_lists_a_check_once_and_a_missing_one_ran_none() -> None:
    with pytest.raises(ValidationError, match="lists a check twice"):
        made("w-1", ("a",), ("a",))
    with pytest.raises(ValidationError, match="no check ran"):
        WrongImplementation(label="w-1", claim="x", made=True)
    with pytest.raises(ValidationError, match="was not made"):
        WrongImplementation(label="w-1", claim="x", made=False, rejected_by=("a",))
