"""A proof task that is too big, split into lemmas and a join, through the controller with a
scripted worker and the real Lean image."""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from lean_split_support import (
    BIG,
    BIG_PROOF,
    FIRST_PROOF,
    plan,
    script,
    submit_split_proof,
)
from slice_support import OWNER, Clock, metered, states

from bundle_fixture import file_evidence, seam
from relay_controller import local
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_domain.acceptance import CheckOutcome
from relay_domain.questions import RUN_PLAN
from relay_domain.splitting import SplitPlan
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
    join: str = BIG_PROOF,
) -> tuple[str, RunState]:
    run_id = submit_split_proof(repo, store, tmp_path)
    worker = metered(file_evidence(store), script(first, plan(axioms), join))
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


JOINS = [
    pytest.param(
        BIG + "-- to be proved\n", "big-axioms failed (axioms: sorryAx)", id="leaves sorry"
    ),
    pytest.param(
        BIG_PROOF.replace("import Lib.Defs\n", "import Lib.Defs\nimport Proofs.Second\n"),
        "big-builds failed",
        id="imports a lemma file",
    ),
    pytest.param(
        "import Lib.Defs\n\ntheorem big (n : Nat) : double n = n + n := rfl\n",
        "big-statement failed (statement: changed",
        id="proves a weaker statement",
    ),
    pytest.param(
        "import Lib.Defs\n\naxiom cheat (n : Nat) : double n + double n = 4 * n\n\n"
        "theorem big (n : Nat) : double n + double n = 4 * n := cheat n\n",
        "axioms: other",
        id="uses an axiom of its own",
    ),
]


@pytest.mark.parametrize(("join", "line"), JOINS)
def test_a_join_that_does_not_prove_the_approved_theorem_is_refused_and_the_task_fails(
    join: str,
    line: str,
    repo: Repo,
    store: LocalStore,
    clock: Callable[[], datetime],
    lean_sandboxes: Sandboxes,
    tmp_path: Path,
) -> None:
    run_id, state = carried(repo, store, clock, lean_sandboxes, tmp_path, join=join)
    assert state is RunState.INCOMPLETE
    first = store.attempts(run_id, "big-join")[0]
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert line in first.detail
    assert all(
        item.state is not AttemptState.ACCEPTED for item in store.attempts(run_id, "big-join")
    )
    found = states(store, run_id)
    assert found["big-join"] is TaskState.FAILED
    assert found["big"] is TaskState.FAILED
    assert store.candidate(run_id) is None or not store.candidate(run_id).checks  # type: ignore[union-attr]


def test_a_new_session_over_the_same_store_verifies_a_lemma_with_the_plans_statement(
    repo: Repo,
    store: LocalStore,
    clock: Callable[[], datetime],
    lean_sandboxes: Sandboxes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = submit_split_proof(repo, store, tmp_path)
    worker = metered(file_evidence(store), script((FIRST_PROOF, FIRST_PROOF)))
    runner = ContainerRunner(lean_sandboxes)

    def stop(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as stopped:
        stopped.setattr(local, "verify", stop)
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, worker, clock, runner=runner, scripted=True)
    assert states(store, run_id)["big-first"] is TaskState.VERIFYING
    run = carry(*seam(store), run_id, worker, clock, runner=runner, scripted=True)
    assert run.state is RunState.PUBLISHING
    assert states(store, run_id)["big"] is TaskState.ACCEPTED
    (accepted,) = (
        a for a in store.attempts(run_id, "big-first") if a.state is AttemptState.ACCEPTED
    )
    assert [c.outcome for c in accepted.checks] == [CheckOutcome.PASSED] * 4


def test_a_plan_the_owner_is_told_to_run_is_still_refused_when_it_writes_a_pinned_file(
    repo: Repo, store: LocalStore, clock: Callable[[], datetime], tmp_path: Path
) -> None:
    run_id = submit_split_proof(repo, store, tmp_path)
    greedy = plan()
    tasks = greedy.model_dump(mode="json")["tasks"]
    tasks[0]["writable_paths"] = ["Proofs/First.lean", "Proofs/Big.lean"]
    reaching = SplitPlan.model_validate({**greedy.model_dump(mode="json"), "tasks": tasks})
    worker = metered(file_evidence(store), script(planned=reaching))
    run = carry(*seam(store), run_id, worker, clock, scripted=True)
    assert run.state is RunState.NEEDS_INPUT
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert "which the approved checks pin" in question.text
    assert RUN_PLAN not in question.choices
    store.answer_question(question, RUN_PLAN, OWNER, clock())
    run = carry(*seam(store), run_id, worker, clock, scripted=True)
    found = states(store, run_id)
    assert not any(name.startswith("big-") for name in found)
    assert found["big"] is not TaskState.ACCEPTED
    assert run.state is not RunState.PUBLISHING
