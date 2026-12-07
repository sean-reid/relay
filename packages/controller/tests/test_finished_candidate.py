"""A candidate the worker handed in is verified even when the budget ran out beside it."""

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from slice_support import GOOD, T0, altered, init_repo, submit_local_slice, write

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.session import Session
from relay_controller.worker import Assignment
from relay_domain.evidence import Evidence
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.scopes import escalated_scope, pool_scope, run_scope, task_scope
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore

GAVE_UP = Step(status=ResultStatus.FAILED, summary="could not do it")
WRONG = write("src/api.txt", "nothing useful\n")
RIGHT = GOOD.tasks["api"][0]
SPENT = "the task's budget is spent, so no attempt can follow"


def api_only(escalation: bool, limit: int = 2) -> Callable[[dict[str, Any]], None]:
    def edit(run: dict[str, Any]) -> None:
        run["tasks"] = run["tasks"][:1]
        run["execution"]["max_semantic_attempts_per_task"] = limit
        if escalation:
            run["execution"]["escalation"] = {
                "to": "top-code@1",
                "task_budget_usd": "12.00",
                "max_attempts": 2,
            }
            run["budget"]["escalation_model_usd"] = "24.00"

    return edit


SCOPES: dict[str, Callable[[Assignment], str]] = {
    "task": lambda a: task_scope(a.run_id, a.task.id),
    "run": lambda a: run_scope(a.run_id),
    "pool": lambda a: pool_scope(a.run_id),
    "escalated": lambda a: escalated_scope(a.run_id, a.task.id),
}


def finishing(scope: Callable[[Assignment], str], rungs: tuple[int, ...] = (0,)) -> Any:
    """A worker whose attempts on `rungs` hand in what the script says and are refused funds by
    the scope the gateway would name, as the real worker leaves it in the attempt's evidence."""

    class Finished(ScriptedWorker):
        def __init__(self, workspace: Any, store: LocalStore, script: Any) -> None:
            super().__init__(script, workspace.commit_all)
            self.store = store

        def work(self, assignment: Assignment) -> TaskResult:
            result = super().work(assignment)
            if assignment.rung not in rungs or result.candidate_commit is None:
                return result
            item = Evidence(
                run_id=assignment.run_id,
                task_id=assignment.task.id,
                attempt_id=assignment.attempt_id,
                number=assignment.number,
                rung=assignment.rung,
                model="m",
                effort="high",
                max_output_tokens=1,
                max_turns=1,
                outcome="candidate",
                refusal_reason="funds",
                refusal_scope=scope(assignment),
                refusal_limit_usd="1",
            )
            FileEvidence(self.store.scratch).write(
                assignment.run_id,
                assignment.task.id,
                assignment.attempt_id,
                item.model_dump_json(exclude_defaults=True).encode(),
            )
            return result.model_copy(update={"budget_spent": True})

    return Finished


class Scene:
    def __init__(self, tmp_path: Path, edit: Callable[[dict[str, Any]], None], name: str = "s"):
        self.store = LocalStore(tmp_path / name)
        self.run_id = submit_local_slice(init_repo(tmp_path / f"{name}-repo"), self.store, edit)
        count = iter(range(1_000_000))
        self.clock: Callable[[], datetime] = lambda: T0 + timedelta(seconds=next(count))

    def carry(self, script: Any, worker: Any) -> Any:
        return carry(
            *seam(self.store),
            self.run_id,
            lambda workspace: worker(workspace, self.store, script),
            self.clock,
        )

    def task(self) -> Any:
        (found,) = [t for t in self.store.tasks(self.run_id) if t.task_id == "api"]
        return found

    def attempts(self) -> Any:
        return self.store.attempts(self.run_id, "api")

    def rationales(self) -> list[str]:
        return [event.rationale for event in self.store.events(self.run_id)]


def scene(tmp_path: Path, escalation: bool = True, limit: int = 2, name: str = "s") -> Scene:
    return Scene(tmp_path, api_only(escalation, limit), name)


def test_a_candidate_beside_a_spent_budget_that_passes_its_checks_is_accepted(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path)
    assert run.carry(altered(api=(RIGHT,)), finishing(SCOPES["task"])).state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.attempts, task.semantic_attempts, task.rung) == (
        TaskState.ACCEPTED,
        1,
        0,
        0,
    )
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.ACCEPTED
    assert attempt.result is not None
    assert attempt.result.candidate_commit == task.accepted_commit
    assert not any(r.startswith("escalating") for r in run.rationales())


@pytest.mark.parametrize("scope", ["task", "run", "pool", "escalated"])
def test_a_finished_candidate_is_accepted_whichever_budget_ran_out(
    tmp_path: Path, scope: str
) -> None:
    run = scene(tmp_path, limit=1)
    script = altered(api=(GAVE_UP, RIGHT))
    worker = finishing(SCOPES[scope], rungs=(0, 1))
    assert run.carry(script, worker).state is RunState.PUBLISHING
    task = run.task()
    assert task.state is TaskState.ACCEPTED
    assert [a.state for a in run.attempts()] == [AttemptState.REJECTED, AttemptState.ACCEPTED]


def test_a_refuted_candidate_beside_a_spent_task_budget_escalates_as_a_result_without_one_does(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path)
    script = altered(api=(WRONG, RIGHT))
    assert run.carry(script, finishing(SCOPES["task"])).state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.rung, task.attempts, task.semantic_attempts) == (
        TaskState.ACCEPTED,
        1,
        2,
        0,
    )
    first, second = run.attempts()
    assert (first.state, first.rung, second.state, second.rung) == (
        AttemptState.REJECTED,
        0,
        AttemptState.ACCEPTED,
        1,
    )
    assert any(
        r.startswith("escalating to top-code@1: the task's budget is spent: ")
        for r in run.rationales()
    )


def test_a_refuted_candidate_beside_a_spent_task_budget_fails_the_task_without_a_dearer_tier(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path, escalation=False, limit=3)
    carried = run.carry(altered(api=(WRONG, RIGHT)), finishing(SCOPES["task"]))
    assert carried.state is RunState.FAILED
    task = run.task()
    assert (task.state, task.attempts, task.semantic_attempts, task.rung) == (
        TaskState.FAILED,
        1,
        1,
        0,
    )
    assert task.blocker.startswith(f"{SPENT} (1 attempt ran): ")
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.REJECTED


@pytest.mark.parametrize(
    ("scope", "words"),
    [("run", "the run's budget"), ("pool", "the escalation pool")],
)
def test_a_refuted_candidate_beside_a_budget_that_is_not_the_tasks_own_never_escalates(
    tmp_path: Path, scope: str, words: str
) -> None:
    run = scene(tmp_path)
    carried = run.carry(altered(api=(WRONG, RIGHT)), finishing(SCOPES[scope]))
    assert carried.state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung, task.attempts) == (TaskState.FAILED, 0, 1)
    assert task.blocker.startswith(f"{words} is spent, so no attempt can follow (1 attempt ran)")


@pytest.mark.parametrize("scope", ["escalated", "pool"])
def test_a_refuted_candidate_beside_a_spent_budget_on_the_dearer_tier_fails_the_task(
    tmp_path: Path, scope: str
) -> None:
    run = scene(tmp_path, limit=1)
    script = altered(api=(GAVE_UP, WRONG, RIGHT))
    assert run.carry(script, finishing(SCOPES[scope], rungs=(1,))).state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung, task.attempts) == (TaskState.FAILED, 1, 2)
    assert [a.rung for a in run.attempts()] == [0, 1]
    words = "the escalated task's budget" if scope == "escalated" else "the escalation pool"
    assert task.blocker.startswith(f"{words} is spent, so no attempt can follow")


def interrupt_after_submission(patch: pytest.MonkeyPatch) -> None:
    real = Session._move

    def move(self: Session, record: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
        moved = real(self, record, target, *args, **kwargs)
        if target is AttemptState.SUBMITTED:
            raise KeyboardInterrupt
        return moved

    patch.setattr(Session, "_move", move)


def shape(run: Scene) -> tuple[Any, ...]:
    task = run.task()
    return (
        task.state,
        task.rung,
        task.attempts,
        task.semantic_attempts,
        [(a.number, a.rung, a.state) for a in run.attempts()],
    )


@pytest.mark.parametrize("steps", [(RIGHT,), (WRONG, RIGHT)], ids=["passes", "fails"])
def test_a_restart_between_the_result_and_its_verification_ends_where_an_uninterrupted_run_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: tuple[Step, ...]
) -> None:
    worker = finishing(SCOPES["task"])
    script = altered(api=steps)
    whole, cut = scene(tmp_path, name="whole"), scene(tmp_path, name="cut")
    whole.carry(script, worker)
    with monkeypatch.context() as patch:
        interrupt_after_submission(patch)
        with pytest.raises(KeyboardInterrupt):
            cut.carry(script, worker)
    assert [a.state for a in cut.attempts()] == [AttemptState.SUBMITTED]
    cut.carry(script, worker)
    assert shape(cut) == shape(whole)
    assert cut.attempts()[0].state is not AttemptState.CRASHED
