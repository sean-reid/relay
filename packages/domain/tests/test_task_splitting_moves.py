from datetime import UTC, datetime
from uuid import uuid4

import pytest

from relay_domain.events import Actor, ActorKind, IllegalTransitionError
from relay_domain.states import TaskState
from relay_domain.tasks import TaskRecord, advance

AT = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
ACTOR = Actor(kind=ActorKind.CONTROLLER, id="test")
COMMIT = "a" * 40


def record(state: TaskState, **changes: object) -> TaskRecord:
    return TaskRecord.model_validate(
        {
            "schema_version": "1.0",
            "run_id": "01234567-aaaa-bbbb-cccc-0123456789ab",
            "task_id": "api",
            "input_revision": "b" * 64,
            "state": state,
            "version": 3,
            "updated_at": AT,
            **changes,
        }
    )


def move(task: TaskRecord, target: TaskState) -> TaskRecord:
    moved, _ = advance(
        task, target, stored_version=3, actor=ACTOR, at=AT, event_id=uuid4(), rationale="test"
    )
    return moved


@pytest.mark.parametrize("state", [TaskState.RUNNING, TaskState.VERIFYING])
def test_a_task_without_a_commit_may_start_splitting(state: TaskState) -> None:
    assert move(record(state), TaskState.SPLITTING).state is TaskState.SPLITTING


def test_a_task_with_an_accepted_commit_may_not_split() -> None:
    with pytest.raises(IllegalTransitionError):
        move(record(TaskState.RUNNING, accepted_commit=COMMIT), TaskState.SPLITTING)


def test_a_split_task_is_accepted_only_with_its_join_and_commit() -> None:
    for held in ({}, {"joined_by": "api-join"}, {"accepted_commit": COMMIT}):
        with pytest.raises(IllegalTransitionError):
            move(record(TaskState.SPLITTING, **held), TaskState.ACCEPTED)
    both = {"joined_by": "api-join", "accepted_commit": COMMIT}
    assert move(record(TaskState.SPLITTING, **both), TaskState.ACCEPTED).joined_by == "api-join"


def test_a_blocked_task_whose_plan_was_allowed_may_split() -> None:
    allowed = record(TaskState.BLOCKED, allowed_plan="api-2")
    assert move(allowed, TaskState.SPLITTING).state is TaskState.SPLITTING


def test_a_bare_blocked_task_may_not_split() -> None:
    with pytest.raises(IllegalTransitionError):
        move(record(TaskState.BLOCKED), TaskState.SPLITTING)


def test_a_pending_task_whose_carried_plan_was_allowed_may_split() -> None:
    allowed = record(TaskState.PENDING, allowed_plan="api-1")
    assert move(allowed, TaskState.SPLITTING).state is TaskState.SPLITTING


@pytest.mark.parametrize("state", [TaskState.PENDING, TaskState.READY])
def test_only_a_running_verifying_or_blocked_task_starts_splitting(state: TaskState) -> None:
    with pytest.raises(IllegalTransitionError):
        move(record(state), TaskState.SPLITTING)
