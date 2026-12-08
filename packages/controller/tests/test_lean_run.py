"""A proof task carried through the controller with a scripted worker and the real Lean image."""

from collections.abc import Callable
from datetime import datetime

import pytest
from lean_support import PROOF_FILE, candidate, submit_lean_proof

from bundle_fixture import seam
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.results import TaskResult
from relay_domain.states import AttemptState, FailureCategory, RunState
from relay_store.local import LocalStore
from repo_fixture import Repo

pytestmark = [pytest.mark.docker, pytest.mark.lean_image, pytest.mark.lean_mathlib]


class Recording(ScriptedWorker):
    def __init__(self, script: Script, workspace: Workspace) -> None:
        super().__init__(script, workspace.commit_all)
        self.assignments: list[Assignment] = []

    def work(self, assignment: Assignment) -> TaskResult:
        self.assignments.append(assignment)
        return super().work(assignment)


def carried(
    store: LocalStore,
    repo: Repo,
    clock: Callable[[], datetime],
    sandboxes: Sandboxes,
    *proofs: str,
) -> tuple[str, RunState, Recording]:
    run_id = submit_lean_proof(repo, store)
    script = Script(tasks={"even-add": tuple(Step(write={PROOF_FILE: text}) for text in proofs)})
    made: list[Recording] = []

    def make(workspace: Workspace) -> Recording:
        made.append(Recording(script, workspace))
        return made[0]

    run = carry(*seam(store), run_id, make, clock, runner=ContainerRunner(sandboxes), scripted=True)
    return run_id, run.state, made[0]


def test_an_honest_proof_is_accepted(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime], lean_sandboxes: Sandboxes
) -> None:
    run_id, state, _ = carried(store, repo, clock, lean_sandboxes, candidate("honest"))
    assert state is RunState.PUBLISHING
    (attempt,) = store.attempts(run_id, "even-add")
    assert attempt.state is AttemptState.ACCEPTED
    assert [(c.check_id, c.outcome) for c in attempt.checks] == [
        ("proof-builds", CheckOutcome.PASSED),
        ("proof-statement", CheckOutcome.PASSED),
        ("proof-axioms", CheckOutcome.PASSED),
        ("proof-kernel", CheckOutcome.PASSED),
    ]


def test_a_changed_statement_is_rejected_and_the_next_attempt_is_told_in_a_fixed_line(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime], lean_sandboxes: Sandboxes
) -> None:
    run_id, state, worker = carried(
        store, repo, clock, lean_sandboxes, candidate("statement_weakened"), candidate("honest")
    )
    assert state is RunState.PUBLISHING
    first, second = store.attempts(run_id, "even-add")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.detail == "proof-statement failed (statement: changed)"
    assert second.state is AttemptState.ACCEPTED
    told = [[(f.attempt, f.check_id, f.lines) for f in a.feedback] for a in worker.assignments]
    assert told == [[], [(1, "proof-statement", ("statement: changed",))]]
