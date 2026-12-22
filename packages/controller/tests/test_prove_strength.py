import pytest

from relay_controller.prove_classify import Kind
from relay_controller.prove_strength import Facts, judge_check, judge_task
from relay_domain.proof import Strength

EXPOSED = "it runs or reads tests/x.py, which the worker may write"
UNKNOWN = "make reads files its arguments do not name"


@pytest.mark.parametrize(
    ("facts", "task_fails", "strength", "ok"),
    [
        (Facts(Kind.FAILS, held_out=True), False, Strength.STRONG, True),
        (Facts(Kind.FAILS, held_out=True, covered=True), False, Strength.STRONG, True),
        (Facts(Kind.FAILS, held_out=True, exposed=EXPOSED), False, Strength.WEAK, True),
        (Facts(Kind.FAILS, held_out=True, unknown=UNKNOWN), False, Strength.WEAK, True),
        (Facts(Kind.FAILS, held_out=True, caution=True), False, Strength.WEAK, True),
        (Facts(Kind.FAILS, covered=True), False, Strength.ADEQUATE, True),
        (Facts(Kind.FAILS, covered=True, exposed=EXPOSED), False, Strength.WEAK, True),
        (Facts(Kind.FAILS, covered=True, unknown=UNKNOWN), False, Strength.WEAK, True),
        (Facts(Kind.FAILS, covered=True, caution=True), False, Strength.WEAK, True),
        (Facts(Kind.FAILS), False, Strength.WEAK, True),
        (Facts(Kind.FAILS, guard=True, covered=True), True, Strength.UNPROVEN, False),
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
    assert judge_check(Facts(Kind.FAILS, covered=True), False).advice is None


def test_a_guard_stands_only_beside_a_plain_check_that_fails() -> None:
    guard = ("g", Facts(Kind.PASSES, guard=True))
    failing = ("f", Facts(Kind.FAILS, covered=True))
    broken = ("b", Facts(Kind.WRONG_REASON))
    other_guard = ("h", Facts(Kind.FAILS, guard=True))
    assert [j.ok for j in judge_task([guard, failing])[0]] == [True, True]
    assert [j.ok for j in judge_task([guard, broken])[0]] == [False, False]
    assert [j.ok for j in judge_task([guard, other_guard])[0]] == [False, False]


def test_a_task_takes_its_weakest_proving_check() -> None:
    checks = [
        ("a", Facts(Kind.FAILS, held_out=True)),
        ("b", Facts(Kind.FAILS, covered=True)),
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


def test_a_fake_that_passes_every_failing_check_leaves_the_task_unproven() -> None:
    both = [
        ("a", Facts(Kind.FAILS, accepted=("x", "y"))),
        ("b", Facts(Kind.FAILS, accepted=("y",))),
    ]
    judged, strength, reason = judge_task(both)
    assert [(j.strength, j.ok) for j in judged] == [(Strength.UNPROVEN, False)] * 2
    assert strength is Strength.UNPROVEN
    assert reason.startswith("a: y laid over the code")


@pytest.mark.parametrize(
    "others",
    [
        [("b", Facts(Kind.FAILS, accepted=("z",)))],
        [("b", Facts(Kind.FAILS))],
        [("b", Facts(Kind.NOT_EXECUTED, structure_ok=True))],
    ],
)
def test_no_shared_fake_keeps_each_accepting_check_weak(others: list[tuple[str, Facts]]) -> None:
    judged, strength, _ = judge_task([("a", Facts(Kind.FAILS, accepted=("y",))), *others])
    assert (judged[0].strength, judged[0].ok) == (Strength.WEAK, True)
    assert strength is Strength.WEAK


def test_a_sole_check_that_accepts_a_fake_is_unproven() -> None:
    judged, strength, _ = judge_task([("a", Facts(Kind.FAILS, accepted=("y",)))])
    assert (judged[0].strength, judged[0].ok, strength) == (
        Strength.UNPROVEN,
        False,
        Strength.UNPROVEN,
    )


def test_a_refactor_of_guards_alone_is_a_guard_task() -> None:
    guards = [("g", Facts(Kind.PASSES, guard=True)), ("h", Facts(Kind.PASSES, guard=True))]
    judged, strength, reason = judge_task(guards, refactor=True)
    assert [(j.strength, j.ok) for j in judged] == [(Strength.GUARD, True)] * 2
    assert (strength, reason) == (Strength.GUARD, "behavior held by 2 regression guards")
    judged, strength, _ = judge_task(guards)
    assert [(j.strength, j.ok) for j in judged] == [(Strength.UNPROVEN, False)] * 2
    assert strength is Strength.UNPROVEN


@pytest.mark.parametrize(
    "other",
    [Facts(Kind.PASSES), Facts(Kind.WRONG_REASON), Facts(Kind.FAILS, guard=True)],
)
def test_a_refactor_with_a_check_that_is_not_sound_is_unproven(other: Facts) -> None:
    _, strength, _ = judge_task(
        [("g", Facts(Kind.PASSES, guard=True)), ("o", other)], refactor=True
    )
    assert strength is Strength.UNPROVEN


def test_a_refactor_with_no_guard_is_unproven() -> None:
    judged, strength, _ = judge_task([("p", Facts(Kind.PASSES))], refactor=True)
    assert (judged[0].strength, judged[0].ok, strength) == (
        Strength.UNPROVEN,
        False,
        Strength.UNPROVEN,
    )


def test_a_refactor_with_a_failing_check_takes_that_checks_strength() -> None:
    both = [("g", Facts(Kind.PASSES, guard=True)), ("f", Facts(Kind.FAILS, covered=True))]
    _, strength, _ = judge_task(both, refactor=True)
    assert strength is Strength.ADEQUATE


def test_a_change_is_held_by_its_guards_beside_a_snapshot_that_fails_now() -> None:
    checks = [
        ("g", Facts(Kind.PASSES, guard=True)),
        ("s", Facts(Kind.FAILS, snapshot=True, covered=True)),
    ]
    judged, strength, _ = judge_task(checks, change=True)
    assert [(item.strength, item.ok) for item in judged] == [
        (Strength.GUARD, True),
        (Strength.ADEQUATE, True),
    ]
    assert strength is Strength.ADEQUATE


def test_another_failing_check_does_not_stand_in_for_the_snapshot_of_a_change() -> None:
    checks = [
        ("g", Facts(Kind.PASSES, guard=True)),
        ("s", Facts(Kind.WRONG_REASON, snapshot=True)),
        ("o", Facts(Kind.FAILS, covered=True)),
    ]
    judged, _, _ = judge_task(checks, change=True)
    assert [(item.strength, item.ok) for item in judged[:2]] == [
        (Strength.UNPROVEN, False),
        (Strength.UNPROVEN, False),
    ]


def test_a_change_with_no_check_that_fails_names_the_snapshot() -> None:
    checks = [("g", Facts(Kind.PASSES, guard=True)), ("s", Facts(Kind.WRONG_REASON, snapshot=True))]
    _, strength, reason = judge_task(checks, change=True)
    assert (strength, reason) == (Strength.UNPROVEN, "no snapshot check of the change fails now")
