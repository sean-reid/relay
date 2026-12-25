"""How strongly a proven check holds the worker to the task, and whether a regression guard stands."""

from collections.abc import Sequence
from dataclasses import dataclass

from relay_controller.prove_classify import Kind, clipped
from relay_domain.proof import PROVING, Strength

MARK_A_GUARD = (
    "mark it a regression guard and pair it with a check that fails now, "
    "or fix the check so it fails"
)


@dataclass(frozen=True)
class Facts:
    """What decides one check's strength. `exposed` and `unknown` are the reasons from
    prove_exposure; `covered` says protected patterns cover every tree path the check names."""

    kind: Kind
    guard: bool = False
    structure_ok: bool = False
    held_out: bool = False
    covered: bool = False
    exposed: str | None = None
    unknown: str | None = None
    caution: bool = False
    accepted: tuple[str, ...] = ()
    snapshot: bool = False
    proof: bool = False


@dataclass(frozen=True)
class Judgement:
    strength: Strength
    ok: bool
    why: str
    advice: str | None = None


REJECT_FAKES = "make it assert on the behavior the task adds, so a trivial implementation fails it"


def _passes(facts: Facts, task_fails: bool, refactor: bool = False) -> Judgement:
    if not facts.guard:
        return Judgement(
            Strength.UNPROVEN, False, "passes now, so it proves nothing", advice=MARK_A_GUARD
        )
    if task_fails:
        return Judgement(Strength.GUARD, True, "a regression guard beside a check that fails now")
    if refactor:
        return Judgement(Strength.GUARD, True, "a regression guard that holds the current behavior")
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
    if facts.accepted:
        return Judgement(
            Strength.WEAK,
            True,
            f"it passes with {facts.accepted[0]} laid over the code",
            advice=REJECT_FAKES,
        )
    if facts.caution:
        return Judgement(
            Strength.WEAK, True, "it fails with an exit status other than 1, so read its output"
        )
    if facts.proof:
        return Judgement(
            Strength.STRONG,
            True,
            "the trusted statement is held out, and the verifier checks the statement and the axioms",
        )
    if facts.exposed is not None:
        return Judgement(Strength.WEAK, True, f"{facts.exposed}, and no protected path covers it")
    if facts.unknown is not None:
        return Judgement(Strength.WEAK, True, f"it cannot be told what it runs: {facts.unknown}")
    if facts.held_out:
        return Judgement(
            Strength.STRONG, True, "held-out files, and nothing it runs is the worker's to change"
        )
    if facts.covered:
        return Judgement(
            Strength.ADEQUATE, True, "protected paths cover every file it runs or reads"
        )
    return Judgement(Strength.WEAK, True, "no file it runs or reads in the tree is protected")


def judge_check(
    facts: Facts, task_fails: bool, common: str | None = None, refactor: bool = False
) -> Judgement:
    """The strength of one check and whether it counts toward a proven handoff. `common` is a
    fake that passes every check of its task that fails now; `refactor` says the task must keep
    its behavior, so a guard needs no failing sibling."""
    if facts.kind is Kind.NOT_EXECUTED:
        return Judgement(Strength.UNPROVEN, facts.structure_ok, "a Lean check, structure only")
    if facts.kind is Kind.WRONG_REASON:
        return Judgement(Strength.UNPROVEN, False, "it did not fail as a check")
    if facts.kind is Kind.PASSES:
        return _passes(facts, task_fails, refactor)
    if common is not None and not facts.guard:
        return Judgement(
            Strength.UNPROVEN,
            False,
            f"{common} laid over the code passes every check of the task that fails now",
            advice=REJECT_FAKES,
        )
    return _fails(facts)


def _common_fake(checks: Sequence[tuple[str, Facts]]) -> str | None:
    """A fake that passes every check of the task that fails now, when each of them was tried
    and the task has no Lean check, which is never tried."""
    if any(f.kind is Kind.NOT_EXECUTED for _, f in checks):
        return None
    failing = [f for _, f in checks if f.kind is Kind.FAILS and not f.guard]
    if not failing:
        return None
    shared = [fake for fake in failing[0].accepted if all(fake in f.accepted for f in failing)]
    return shared[0] if shared else None


def judge_task(
    checks: Sequence[tuple[str, Facts]], refactor: bool = False, change: bool = False
) -> tuple[list[Judgement], Strength, str]:
    """A judgement for each (id, facts) of one task, and the task's weakest proving strength.
    A refactor whose checks are all sound and include a guard is a guard task. A change is held
    by its guards beside a snapshot check that fails now, so no other check stands in for it."""
    task_fails = any(
        f.kind is Kind.FAILS and not f.guard and (f.snapshot or not change) for _, f in checks
    )
    common = _common_fake(checks)
    judged = [judge_check(facts, task_fails, common, refactor) for _, facts in checks]
    proving = [
        (name, item)
        for (name, _), item in zip(checks, judged, strict=True)
        if item.strength in PROVING
    ]
    if not proving and refactor:
        held = [item for item in judged if item.strength is Strength.GUARD]
        if held and all(item.strength is not Strength.UNPROVEN for item in judged):
            return (
                judged,
                Strength.GUARD,
                f"behavior held by {len(held)} regression guard" + ("" if len(held) == 1 else "s"),
            )
    if not proving:
        for (name, facts), item in zip(checks, judged, strict=True):
            if facts.accepted and not item.ok and item.strength is Strength.UNPROVEN:
                return judged, Strength.UNPROVEN, clipped(f"{name}: {item.why}")
        if change and not any(f.snapshot and f.kind is Kind.FAILS for _, f in checks):
            return judged, Strength.UNPROVEN, "no snapshot check of the change fails now"
        return judged, Strength.UNPROVEN, "no check of the task is proven to fail now"
    name, weakest = min(proving, key=lambda pair: PROVING[pair[1].strength])
    return judged, weakest.strength, clipped(f"{name}: {weakest.why}")
