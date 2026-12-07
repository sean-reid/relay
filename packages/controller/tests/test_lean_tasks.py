"""Lean checks of several tasks checked together, as the combined candidate does."""

import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from lean_support import lean

from relay_controller.check_result import Executed
from relay_controller.combine import Combining
from relay_controller.lean_checks import run_all_checks
from relay_controller.lean_steps import Plan, groups
from relay_domain.acceptance import CheckDefinition, CheckOutcome

SHARED = "Proofs/A.lean"


def proof_checks(
    tmp_path: Path, name: str, axiom: str, proof_file: str = SHARED
) -> tuple[list[CheckDefinition], dict[str, dict[str, Path]]]:
    source = tmp_path / f"{name}.lean"
    text = f"theorem {name} : True := by\n  sorry\n"
    source.write_text(text)
    base = {"proof_file": proof_file}
    challenge = {
        "id": f"{name}-challenge",
        "target": f"t/{name}.lean",
        "target_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    checks = [
        lean("lean_build", 600, id=f"{name}-build", **base),
        lean("lean_challenge", 700, **challenge, **base),
        lean("lean_axioms", 800, id=f"{name}-axioms", allowed_axioms=[axiom], **base),
        lean("lean_recheck", 900, id=f"{name}-recheck", **base),
    ]
    return checks, {f"{name}-challenge": {f"t/{name}.lean": source}}


class Spy:
    """A runner that passes every Lean check and remembers what each group was given."""

    isolated = True

    def __init__(self) -> None:
        self.seen: list[tuple[tuple[str, ...], str, list[str]]] = []

    def lean(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
        reuse: Any = None,
    ) -> dict[str, Executed]:
        self.seen.append((plan.allowed_axioms, trusted.read_text(), [d.id for d in definitions]))
        for log in logs.values():
            log.write_text("")
        return {d.id: Executed(CheckOutcome.PASSED, 0, "") for d in definitions}


def combining(first: list[CheckDefinition], second: list[CheckDefinition]) -> Combining:
    """The part of a combined run that decides which checks it runs and whose they are."""
    tasks = [
        SimpleNamespace(id="one", acceptance_checks=[c.id for c in first]),
        SimpleNamespace(id="two", acceptance_checks=[c.id for c in second]),
    ]
    every = {c.id: c for c in (*first, *second)}
    session: Any = object.__new__(Combining)
    session.manifest = SimpleNamespace(tasks=tasks)
    session.acceptance = SimpleNamespace(check=lambda check_id: every[check_id])
    return session  # type: ignore[no-any-return]


def test_two_tasks_that_share_a_proof_file_are_still_judged_with_their_own_trusted_file(
    tmp_path: Path,
) -> None:
    first, files_one = proof_checks(tmp_path, "one", "propext")
    second, files_two = proof_checks(tmp_path, "two", "Classical.choice")
    session = combining(first, second)
    definitions = session._run_definitions()
    assert len(groups(definitions)) == 1
    spy = Spy()
    records = run_all_checks(
        definitions,
        tmp_path,
        "c" * 40,
        tmp_path / "run",
        "combined",
        spy,  # type: ignore[arg-type]
        files_one | files_two,
        owners=session._owners(),
    )
    assert spy.seen == [
        (("propext",), "theorem one : True := by\n  sorry\n", [c.id for c in first]),
        (("Classical.choice",), "theorem two : True := by\n  sorry\n", [c.id for c in second]),
    ]
    assert {r.outcome for r in records} == {CheckOutcome.PASSED}


def test_a_failure_in_the_second_task_is_not_hidden_by_the_first(tmp_path: Path) -> None:
    first, files_one = proof_checks(tmp_path, "one", "propext", "Proofs/A.lean")
    second, files_two = proof_checks(tmp_path, "two", "propext", "Proofs/B.lean")
    session = combining(first, second)

    class Judging(Spy):
        def lean(self, plan: Plan, definitions: Sequence[CheckDefinition], *rest: Any) -> Any:
            found = super().lean(plan, definitions, *rest)
            if plan.proof_file == "Proofs/B.lean":
                found["two-recheck"] = Executed(CheckOutcome.FAILED, 0, "kernel: rejected")
            return found

    records = run_all_checks(
        session._run_definitions(),
        tmp_path,
        "c" * 40,
        tmp_path / "run",
        "combined",
        Judging(),  # type: ignore[arg-type]
        files_one | files_two,
        owners=session._owners(),
    )
    by_id = {r.check_id: r.outcome for r in records}
    assert [by_id[f"one-{k}"] for k in ("build", "challenge", "axioms", "recheck")] == [
        CheckOutcome.PASSED
    ] * 4
    assert by_id["two-recheck"] is CheckOutcome.FAILED
    assert by_id["two-challenge"] is CheckOutcome.PASSED
