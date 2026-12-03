import pytest

from relay_controller.prove_classify import Kind
from relay_controller.prove_strength import Facts, judge_check, judge_task
from relay_domain.proof import Strength


@pytest.mark.parametrize(
    ("facts", "task_fails", "strength", "ok"),
    [
        (Facts(Kind.FAILS, held_out=True, protected=True), False, Strength.STRONG, True),
        (Facts(Kind.FAILS, held_out=True), False, Strength.WEAK, True),
        (Facts(Kind.FAILS, protected=True), False, Strength.ADEQUATE, True),
        (Facts(Kind.FAILS, protected=True, exposed=True), False, Strength.WEAK, True),
        (Facts(Kind.FAILS), False, Strength.WEAK, True),
        (Facts(Kind.FAILS, protected=True, caution=True), False, Strength.WEAK, True),
        (
            Facts(Kind.FAILS, held_out=True, protected=True, caution=True),
            False,
            Strength.WEAK,
            True,
        ),
        (Facts(Kind.FAILS, guard=True, protected=True), True, Strength.UNPROVEN, False),
        (Facts(Kind.PASSES), True, Strength.UNPROVEN, False),
        (Facts(Kind.PASSES, guard=True), True, Strength.GUARD, True),
        (Facts(Kind.PASSES, guard=True), False, Strength.UNPROVEN, False),
        (Facts(Kind.WRONG_REASON), True, Strength.UNPROVEN, False),
        (Facts(Kind.WRONG_REASON, guard=True), True, Strength.UNPROVEN, False),
        (Facts(Kind.NOT_EXECUTED, structure_ok=True), False, Strength.UNPROVEN, True),
        (Facts(Kind.NOT_EXECUTED, structure_ok=False), False, Strength.UNPROVEN, False),
    ],
)
def test_each_check_gets_one_strength_and_a_verdict(
    facts: Facts, task_fails: bool, strength: Strength, ok: bool
) -> None:
    found = judge_check(facts, task_fails)
    assert (found.strength, found.ok) == (strength, ok)


def test_a_refused_check_says_how_to_proceed() -> None:
    assert "regression guard" in (judge_check(Facts(Kind.PASSES), True).advice or "")
    assert "regression_guard" in (judge_check(Facts(Kind.FAILS, guard=True), True).advice or "")
    assert judge_check(Facts(Kind.FAILS, protected=True), False).advice is None


def test_a_guard_stands_only_beside_a_plain_check_that_fails() -> None:
    guard = ("g", Facts(Kind.PASSES, guard=True))
    failing = ("f", Facts(Kind.FAILS, protected=True))
    broken = ("b", Facts(Kind.WRONG_REASON))
    other_guard = ("h", Facts(Kind.FAILS, guard=True))
    assert [j.ok for j in judge_task([guard, failing])[0]] == [True, True]
    assert [j.ok for j in judge_task([guard, broken])[0]] == [False, False]
    assert [j.ok for j in judge_task([guard, other_guard])[0]] == [False, False]


def test_a_task_takes_its_weakest_proving_check() -> None:
    checks = [
        ("a", Facts(Kind.FAILS, held_out=True, protected=True)),
        ("b", Facts(Kind.FAILS, protected=True)),
        ("c", Facts(Kind.FAILS)),
        ("d", Facts(Kind.PASSES, guard=True)),
    ]
    _, strength, reason = judge_task(checks)
    assert strength is Strength.WEAK
    assert reason.startswith("c: ")
    _, strength, reason = judge_task(checks[:2])
    assert (strength, reason.startswith("b: ")) == (Strength.ADEQUATE, True)
    _, strength, _ = judge_task(checks[:1])
    assert strength is Strength.STRONG


def test_a_task_with_nothing_proving_is_unproven() -> None:
    _, strength, reason = judge_task([("x", Facts(Kind.NOT_EXECUTED, structure_ok=True))])
    assert strength is Strength.UNPROVEN
    assert "no check" in reason
