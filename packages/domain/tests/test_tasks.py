from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from relay_domain.events import (
    Actor,
    ActorKind,
    EntityKind,
    Event,
    IllegalTransitionError,
    StaleVersionError,
)
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord, advance, attempt_route_policy

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
CONTROLLER = Actor(kind=ActorKind.CONTROLLER, id="local")
EVENT_ID = UUID("00000000-0000-4000-8000-000000000001")
REVISION = "a" * 64


def _task(state: TaskState = TaskState.PENDING, version: int = 0) -> TaskRecord:
    return TaskRecord(
        schema_version="1.0",
        run_id="run-0001",
        task_id="api",
        input_revision=REVISION,
        state=state,
        version=version,
        updated_at=T0,
    )


def _attempt() -> AttemptRecord:
    return AttemptRecord(
        schema_version="1.0",
        run_id="run-0001",
        task_id="api",
        attempt_id="api-1",
        number=1,
        input_revision=REVISION,
        state=AttemptState.CLAIMED,
        version=0,
        holder="local-worker",
        fencing_token=1,
        base_commit="1" * 40,
        updated_at=T0,
    )


def _advance[R: (TaskRecord, AttemptRecord)](
    record: R,
    target: RunState | TaskState | AttemptState,
    stored_version: int | None = None,
    at: datetime = T0,
) -> tuple[R, Event]:
    return advance(
        record,
        target,
        stored_version=record.version if stored_version is None else stored_version,
        actor=CONTROLLER,
        at=at,
        event_id=EVENT_ID,
        rationale="because",
    )


def test_a_move_keeps_the_callers_other_changes_and_writes_the_event() -> None:
    later = T0 + timedelta(minutes=5)
    changed = _task().model_copy(update={"blocker": "", "attempts": 1})
    moved, event = _advance(changed, TaskState.READY, at=later)
    assert (moved.state, moved.version, moved.attempts, moved.updated_at) == (
        TaskState.READY,
        1,
        1,
        later,
    )
    assert (event.entity, event.task_id, event.attempt_id) == (EntityKind.TASK, "api", None)
    assert (event.prior_state, event.new_state, event.new_version) == ("pending", "ready", 1)
    assert event.input_revision == REVISION


def test_an_attempt_event_names_its_attempt() -> None:
    moved, event = _advance(_attempt(), AttemptState.RUNNING)
    assert moved.state is AttemptState.RUNNING
    assert (event.entity, event.task_id, event.attempt_id) == (EntityKind.ATTEMPT, "api", "api-1")


def test_a_record_read_before_someone_else_moved_it_is_stale() -> None:
    with pytest.raises(StaleVersionError):
        _advance(_task(), TaskState.READY, stored_version=1)


def test_an_illegal_move_and_a_state_of_another_record_are_refused() -> None:
    with pytest.raises(IllegalTransitionError):
        _advance(_task(), TaskState.ACCEPTED)
    with pytest.raises(TypeError):
        _advance(_task(), RunState.RUNNING)


def test_records_stored_without_the_route_fields_load_with_defaults() -> None:
    for record in (_task(), _attempt()):
        stored = record.model_dump_json(exclude={"route_policy", "rung"})
        assert "rung" not in stored
        loaded = type(record).model_validate_json(stored)
        assert loaded.rung == 0
        assert getattr(loaded, "route_policy", None) is None


def test_the_route_fields_survive_a_round_trip() -> None:
    attempt = _attempt().model_copy(update={"route_policy": "top-code@1", "rung": 1})
    again = AttemptRecord.model_validate_json(attempt.model_dump_json())
    assert (again.route_policy, again.rung) == ("top-code@1", 1)


def test_an_attempt_is_reported_under_its_own_policy_before_its_tasks() -> None:
    bare = _attempt()
    assert attempt_route_policy(bare, "standard-code@1") == "standard-code@1"
    own = bare.model_copy(update={"route_policy": "top-code@1"})
    assert attempt_route_policy(own, "standard-code@1") == "top-code@1"
    assert attempt_route_policy(own, None) == "top-code@1"
    assert attempt_route_policy(bare, None) is None
