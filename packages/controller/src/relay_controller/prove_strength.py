"""How strongly a proven check holds the worker to the task, and whether a regression guard stands."""

from collections.abc import Sequence
from dataclasses import dataclass

from relay_controller.prove_classify import Kind, clipped
from relay_domain.proof import Strength

PROVING = {Strength.WEAK: 0, Strength.ADEQUATE: 1, Strength.STRONG: 2}
MARK_A_GUARD = (
    "mark it a regression guard and pair it with a check that fails now, "
    "or fix the check so it fails"
)


@dataclass(frozen=True)
class Facts:
    """What decides one check's strength; `exposed` is a program the worker may write."""

    kind: Kind
    guard: bool = False
    structure_ok: bool = False
    held_out: bool = False
    protected: bool = False
    exposed: bool = False
    caution: bool = False


@dataclass(frozen=True)
class Judgement:
    strength: Strength
    ok: bool
    why: str
    advice: str | None = None


def _passes(facts: Facts, task_fails: bool) -> Judgement:
    if not facts.guard:
        return Judgement(
            Strength.UNPROVEN, False, "passes now, so it proves nothing", advice=MARK_A_GUARD
        )
    if task_fails:
        return Judgement(Strength.GUARD, True, "a regression guard beside a check that fails now")
    return Judgement(
        Strength.UNPROVEN,
        False,
        "a guard with no check of its task failing now",
        advice="fix another check of the task so it fails now",
    )


def _fails(facts: Facts) -> Judgement:
    if facts.guard:
        return Judgement(
            Strength.UNPROVEN,
            False,
            "marked a regression guard but fails now, so it guards nothing",
            advice="drop regression_guard, or fix the check so it passes now",
        )
    if facts.caution:
        return Judgement(Strength.WEAK, True, "its failing exit status is unusual")
    if not facts.protected:
        return Judgement(Strength.WEAK, True, "no protected paths, so the worker could edit it")
    if facts.held_out:
        return Judgement(Strength.STRONG, True, "held-out files and protected paths")
    if facts.exposed:
        return Judgement(Strength.WEAK, True, "it runs a path the worker may write")
    return Judgement(Strength.ADEQUATE, True, "protected paths cover what it runs")


def judge_check(facts: Facts, task_fails: bool) -> Judgement:
    """The strength of one check and whether it counts toward a proven handoff."""
    if facts.kind is Kind.NOT_EXECUTED:
        return Judgement(Strength.UNPROVEN, facts.structure_ok, "a Lean check, structure only")
    if facts.kind is Kind.WRONG_REASON:
        return Judgement(Strength.UNPROVEN, False, "it did not fail as a check")
    if facts.kind is Kind.PASSES:
        return _passes(facts, task_fails)
    return _fails(facts)


def judge_task(checks: Sequence[tuple[str, Facts]]) -> tuple[list[Judgement], Strength, str]:
    """A judgement for each (id, facts) of one task, and the task's weakest proving strength."""
    task_fails = any(f.kind is Kind.FAILS and not f.guard for _, f in checks)
    judged = [judge_check(facts, task_fails) for _, facts in checks]
    proving = [
        (name, item)
        for (name, _), item in zip(checks, judged, strict=True)
        if item.strength in PROVING
    ]
    if not proving:
        return judged, Strength.UNPROVEN, "no check of the task is proven to fail now"
    name, weakest = min(proving, key=lambda pair: PROVING[pair[1].strength])
    return judged, weakest.strength, clipped(f"{name}: {weakest.why}")
