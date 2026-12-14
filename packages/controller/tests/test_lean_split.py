"""A proof task that is too big, split into lemmas and a join, through the controller with a
scripted worker and the real Lean image."""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from lean_split_support import (
    FIRST_PROOF,
    plan,
    script,
    submit_split_proof,
)
from slice_support import Clock, metered, states

from bundle_fixture import file_evidence, seam
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]


def carried(
    repo: Repo,
    store: LocalStore,
    clock: Clock,
    sandboxes: Sandboxes,
    tmp_path: Path,
    first: tuple[str, ...] = (FIRST_PROOF,),
    axioms: list[str] | None = None,
) -> tuple[str, RunState]:
    run_id = submit_split_proof(repo, store, tmp_path)
    worker = metered(file_evidence(store), script(first, plan(axioms)))
    run = carry(
        *seam(store), run_id, worker, clock, runner=ContainerRunner(sandboxes), scripted=True
    )
    return run_id, run.state


def test_a_proof_that_is_too_big_is_proved_by_lemmas_and_a_join(
    repo: Repo,
    store: LocalStore,
    clock: Callable[[], datetime],
    lean_sandboxes: Sandboxes,
    tmp_path: Path,
) -> None:
    run_id, state = carried(repo, store, clock, lean_sandboxes, tmp_path)
    assert state is RunState.PUBLISHING
    assert states(store, run_id) == dict.fromkeys(
        ["big", "big-first", "big-second", "big-join"], TaskState.ACCEPTED
    )
    for task in ("big-first", "big-second"):
        (attempt,) = store.attempts(run_id, task)
        assert [(c.check_id.removeprefix(f"{task}-"), c.outcome) for c in attempt.checks] == [
            (suffix, CheckOutcome.PASSED) for suffix in ("builds", "statement", "axioms", "kernel")
        ]
    (join,) = store.attempts(run_id, "big-join")
    assert [(c.check_id, c.outcome) for c in join.checks] == [
        (f"big-{suffix}", CheckOutcome.PASSED)
        for suffix in ("builds", "statement", "axioms", "kernel")
    ]
    tasks = {item.task_id: item for item in store.tasks(run_id)}
    assert tasks["big"].joined_by == "big-join"
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [check.check_id for check in candidate.checks] == [
        f"big-{suffix}" for suffix in ("builds", "statement", "axioms", "kernel")
    ]
    assert all(check.outcome is CheckOutcome.PASSED for check in candidate.checks)


CLASSICAL = FIRST_PROOF.replace("rfl", "have _ := Classical.em (n = 0)\n  rfl")
REFUSED = [
    pytest.param(FIRST_PROOF.replace("rfl", "sorry"), None, "axioms: sorryAx", id="sorry"),
    pytest.param(CLASSICAL, ["propext"], "axioms: other", id="axiom outside the lemma's own"),
    pytest.param(
        FIRST_PROOF.replace("double n = n + n", "double n = n + n + 0"),
        None,
        "statement: changed",
        id="statement",
    ),
]


@pytest.mark.parametrize(("proof", "axioms", "line"), REFUSED)
def test_a_lemma_proof_that_breaks_its_checks_is_refused_and_the_next_attempt_goes_on(
    proof: str,
    axioms: list[str] | None,
    line: str,
    repo: Repo,
    store: LocalStore,
    clock: Callable[[], datetime],
    lean_sandboxes: Sandboxes,
    tmp_path: Path,
) -> None:
    run_id, state = carried(
        repo, store, clock, lean_sandboxes, tmp_path, (proof, FIRST_PROOF), axioms
    )
    assert state is RunState.PUBLISHING
    first, second = store.attempts(run_id, "big-first")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert line in first.detail
    assert second.state is AttemptState.ACCEPTED
    assert states(store, run_id)["big"] is TaskState.ACCEPTED
