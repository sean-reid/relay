"""A month's limit ends a direct run's attempt without failing or counting anything."""

from pathlib import Path

import pytest
from question_support import Slice, Ticking
from slice_support import GOOD, init_repo

from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker
from relay_controller.worker import Assignment
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_gateway.admission import (
    AttemptBinding,
    attempt_scope,
    month_scope,
    run_scope,
    task_scope,
)
from relay_gateway.serve import FundsRefusal
from relay_store.backend import file_backend
from relay_worker.run import _MonthWatch
from relay_worker.sdk_worker import MonthClosedError, _out_of_funds

BINDING = AttemptBinding(
    run_id="run-1",
    task_id="api",
    attempt_id="api-1",
    month="2026-12",
    model="claude-sonnet-5-5",
    max_output_tokens=1000,
)


class Closed(ScriptedWorker):
    def work(self, assignment: Assignment) -> TaskResult:
        raise MonthClosedError("the limit for 2026-12 is reached")


def test_a_month_refusal_ends_the_run_after_one_attempt_and_fails_nothing(tmp_path: Path) -> None:
    backend = file_backend(tmp_path / "store")
    run = Slice(backend, init_repo(tmp_path / "project"), Ticking())
    closed: list[str] = []
    record = carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        run.run_id,
        lambda workspace: _MonthWatch(Closed(GOOD, workspace.commit_all), closed),
        run.clock,
        evidence=backend.evidence,
        pace=lambda _: bool(closed),
    )
    assert record.state is RunState.RUNNING
    assert closed == ["the limit for 2026-12 is reached"]
    (attempt,) = backend.records.attempts(run.run_id, "api")
    assert (attempt.state, attempt.failure_category) == (
        AttemptState.CRASHED,
        FailureCategory.INFRASTRUCTURE,
    )
    assert "the limit for 2026-12 is reached" in attempt.detail
    (task,) = [t for t in backend.records.tasks(run.run_id) if t.task_id == "api"]
    assert (task.state, task.semantic_attempts, task.infrastructure_retries) == (
        TaskState.READY,
        0,
        1,
    )
    assert run.questions == ()


@pytest.mark.parametrize(
    ("scope", "spent"),
    [
        (attempt_scope("run-1", "api", "api-1"), False),
        (task_scope("run-1", "api"), True),
        (run_scope("run-1"), True),
        (month_scope("2026-12"), False),
    ],
    ids=["attempt", "task", "run", "month"],
)
def test_only_a_task_or_run_scope_marks_the_budget_spent(scope: str, spent: bool) -> None:
    result = _out_of_funds(FundsRefusal(scope=scope, limit=1_000_000_000), BINDING)
    assert result.status is ResultStatus.FAILED
    assert result.budget_spent is spent
    assert scope in result.summary
