from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.events import (
    Actor,
    ActorKind,
    EntityKind,
    Event,
    IllegalTransitionError,
    StaleVersionError,
)
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import (
    AttemptRecord,
    CandidateRecord,
    CarriedFrom,
    CheckRecord,
    KeptBundle,
    TaskRecord,
    advance,
    attempt_route_policy,
)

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
        _advance(_task(), TaskState.RUNNING)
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


def _check(**changes: object) -> CheckRecord:
    return CheckRecord(
        check_id="proof-build",
        version=1,
        adapter=CheckAdapter.LEAN_BUILD,
        outcome=CheckOutcome.PASSED,
        commit="1" * 40,
        **changes,
    )


def test_a_check_stored_before_the_digest_existed_loads_without_one() -> None:
    stored = (
        '{"check_id":"proof-build","version":1,"adapter":"lean_build","outcome":"passed",'
        '"commit":"' + "1" * 40 + '","argv":[],"exit_status":null,"detail":"",'
        '"output":null,"output_sha256":null,"held_out":false}'
    )
    assert CheckRecord.model_validate_json(stored).input_digest is None


def test_a_check_without_a_digest_serializes_without_the_key() -> None:
    assert "input_digest" not in _check().model_dump_json()
    attempt = _attempt().model_copy(update={"checks": (_check(),)})
    assert "input_digest" not in attempt.model_dump_json()


def test_a_digest_survives_a_round_trip_inside_a_candidate() -> None:
    candidate = CandidateRecord(
        schema_version="1.0",
        run_id="run-0001",
        base_commit="1" * 40,
        head="2" * 40,
        checks=(_check(input_digest="d" * 64),),
    )
    again = CandidateRecord.model_validate_json(candidate.model_dump_json())
    assert again.checks[0].input_digest == "d" * 64


def test_a_digest_must_be_a_sha256() -> None:
    with pytest.raises(ValueError, match="input_digest"):
        _check(input_digest="not-a-digest")


def test_a_task_record_without_a_bundle_serializes_without_the_field() -> None:
    record = _task()
    assert "bundle" not in record.model_dump(mode="json")
    assert TaskRecord.model_validate(record.model_dump(mode="json")) == record


def test_a_task_record_keeps_its_bundle_name_size_and_digest() -> None:
    kept = KeptBundle(name="bundles/api.bundle", size=12, sha256="b" * 64)
    record = _task().model_copy(update={"bundle": kept})
    data = record.model_dump(mode="json")
    assert data["bundle"] == {"name": "bundles/api.bundle", "size": 12, "sha256": "b" * 64}
    assert TaskRecord.model_validate(data).bundle == kept


def test_an_attempt_record_serializes_a_kept_bundle_only_when_it_has_one() -> None:
    plain = _attempt()
    assert "bundle" not in plain.model_dump(mode="json")
    kept = KeptBundle(name="bundles/attempts/api-1.bundle", size=12, sha256="b" * 64)
    data = plain.model_copy(update={"bundle": kept}).model_dump(mode="json")
    assert data["bundle"] == {
        "name": "bundles/attempts/api-1.bundle",
        "size": 12,
        "sha256": "b" * 64,
    }
    assert AttemptRecord.model_validate(data).bundle == kept


def test_a_task_record_keeps_where_a_carried_task_came_from() -> None:
    plain = _task()
    assert "carried" not in plain.model_dump(mode="json")
    origin = CarriedFrom(
        run_id="run-0000",
        task_id="api",
        attempt_id="api-1",
        commit="2" * 40,
        base_commit="1" * 40,
        fingerprint="c" * 64,
        check_fingerprints={"api-has-reach": "d" * 64},
    )
    record = plain.model_copy(update={"carried": origin})
    assert TaskRecord.model_validate(record.model_dump(mode="json")).carried == origin


def test_a_pending_task_can_be_accepted_as_carried_and_nothing_else_skips_ahead() -> None:
    origin = CarriedFrom(
        run_id="run-0000",
        task_id="api",
        attempt_id="api-1",
        commit="2" * 40,
        base_commit="1" * 40,
        fingerprint="c" * 64,
        check_fingerprints={},
    )
    carried = _task().model_copy(update={"carried": origin, "accepted_commit": "2" * 40})
    moved, _ = _advance(carried, TaskState.ACCEPTED)
    assert moved.state is TaskState.ACCEPTED
    with pytest.raises(IllegalTransitionError):
        _advance(_task(), TaskState.ACCEPTED)
    with pytest.raises(IllegalTransitionError):
        _advance(_task(TaskState.READY), TaskState.ACCEPTED)
