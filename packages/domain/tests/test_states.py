import itertools
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest
from pydantic import ValidationError

from relay_domain.events import (
    Actor,
    ActorKind,
    EntityKind,
    IllegalTransitionError,
    StaleVersionError,
    transition,
)
from relay_domain.states import (
    ATTEMPT_TRANSITIONS,
    RUN_TRANSITIONS,
    TASK_TRANSITIONS,
    AttemptState,
    RunState,
    TaskState,
    is_terminal,
)
from relay_domain.tasks import CarriedFrom, TaskRecord, advance

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
CONTROLLER = Actor(kind=ActorKind.CONTROLLER, id="controller-1")
EVENT_ID = UUID("00000000-0000-4000-8000-000000000001")
REVISION = "a" * 64


def test_every_state_has_a_row_and_targets_exist() -> None:
    assert set(RUN_TRANSITIONS) == set(RunState)
    assert set(TASK_TRANSITIONS) == set(TaskState)
    assert set(ATTEMPT_TRANSITIONS) == set(AttemptState)


def test_terminal_run_outcomes_are_distinct_and_final() -> None:
    terminal = {state for state in RunState if is_terminal(state)}
    assert terminal == {
        RunState.MERGED,
        RunState.COMPLETED_WITH_PR,
        RunState.INCOMPLETE,
        RunState.FAILED,
        RunState.CANCELLED,
    }


def test_the_happy_path_is_walkable() -> None:
    path = [
        RunState.DRAFT,
        RunState.PREFLIGHT,
        RunState.READY,
        RunState.QUEUED,
        RunState.RUNNING,
        RunState.VERIFYING,
        RunState.PUBLISHING,
        RunState.MERGED,
    ]
    for current, target in itertools.pairwise(path):
        assert target in RUN_TRANSITIONS[current]


def test_only_publishing_reaches_merged() -> None:
    sources = {state for state, targets in RUN_TRANSITIONS.items() if RunState.MERGED in targets}
    assert sources == {RunState.PUBLISHING}


def test_nothing_skips_verification_on_the_way_to_publishing() -> None:
    sources = {
        state for state, targets in RUN_TRANSITIONS.items() if RunState.PUBLISHING in targets
    }
    assert sources == {RunState.VERIFYING}


def test_a_changed_head_sends_publishing_back_to_verifying() -> None:
    assert RunState.VERIFYING in RUN_TRANSITIONS[RunState.PUBLISHING]


def test_a_combined_check_can_stop_to_ask_the_owner() -> None:
    assert RunState.NEEDS_INPUT in RUN_TRANSITIONS[RunState.VERIFYING]


def test_publishing_can_stop_without_merging() -> None:
    assert {RunState.FAILED, RunState.INCOMPLETE, RunState.PAUSED, RunState.CANCELLED} <= (
        RUN_TRANSITIONS[RunState.PUBLISHING]
    )


def test_a_run_waiting_on_the_owner_can_be_paused_and_a_paused_one_cannot_wait() -> None:
    assert RunState.PAUSED in RUN_TRANSITIONS[RunState.NEEDS_INPUT]
    assert RunState.NEEDS_INPUT not in RUN_TRANSITIONS[RunState.PAUSED]
    entering = {state for state, targets in RUN_TRANSITIONS.items() if RunState.PAUSED in targets}
    assert entering == {
        RunState.QUEUED,
        RunState.RUNNING,
        RunState.VERIFYING,
        RunState.PUBLISHING,
        RunState.NEEDS_INPUT,
    }
    assert RUN_TRANSITIONS[RunState.PAUSED] == {RunState.QUEUED, RunState.CANCELLED}


def test_every_live_run_state_can_be_cancelled() -> None:
    for state in RunState:
        if not is_terminal(state):
            assert RunState.CANCELLED in RUN_TRANSITIONS[state], state


def test_a_fenced_attempt_stays_fenced() -> None:
    assert is_terminal(AttemptState.FENCED)
    for state in (AttemptState.CLAIMED, AttemptState.RUNNING, AttemptState.SUBMITTED):
        assert AttemptState.FENCED in ATTEMPT_TRANSITIONS[state]
    assert AttemptState.ACCEPTED not in ATTEMPT_TRANSITIONS[AttemptState.RUNNING]


def test_transition_writes_an_event_and_advances_the_version() -> None:
    state, version, event = transition(
        current=RunState.QUEUED,
        target=RunState.RUNNING,
        version=4,
        expected_version=4,
        event_id=EVENT_ID,
        at=NOW,
        actor=CONTROLLER,
        run_id="run-0001",
        input_revision=REVISION,
        rationale="capacity and budget available",
    )
    assert (state, version) == (RunState.RUNNING, 5)
    assert event.entity is EntityKind.RUN
    assert (event.prior_state, event.new_state) == ("queued", "running")
    assert (event.prior_version, event.new_version) == (4, 5)


def test_a_stale_writer_loses() -> None:
    with pytest.raises(StaleVersionError):
        transition(
            current=RunState.QUEUED,
            target=RunState.RUNNING,
            version=5,
            expected_version=4,
            event_id=EVENT_ID,
            at=NOW,
            actor=CONTROLLER,
            run_id="run-0001",
            input_revision=REVISION,
            rationale="late",
        )


def test_illegal_moves_are_refused() -> None:
    with pytest.raises(IllegalTransitionError, match="run cannot move from merged to running"):
        transition(
            current=RunState.MERGED,
            target=RunState.RUNNING,
            version=9,
            expected_version=9,
            event_id=EVENT_ID,
            at=NOW,
            actor=CONTROLLER,
            run_id="run-0001",
            input_revision=REVISION,
            rationale="reopen",
        )
    with pytest.raises(IllegalTransitionError, match="task cannot move from running to accepted"):
        transition(
            current=TaskState.RUNNING,
            target=TaskState.ACCEPTED,
            version=1,
            expected_version=1,
            event_id=EVENT_ID,
            at=NOW,
            actor=CONTROLLER,
            run_id="run-0001",
            task_id="lean-proof",
            input_revision=REVISION,
            rationale="worker says it passed",
        )


def test_events_are_utc_and_scoped() -> None:
    pacific = timezone(timedelta(hours=-8))
    for bad_time in (NOW.replace(tzinfo=None), NOW.astimezone(pacific)):
        with pytest.raises(ValidationError, match="UTC"):
            transition(
                current=RunState.DRAFT,
                target=RunState.PREFLIGHT,
                version=0,
                expected_version=0,
                event_id=EVENT_ID,
                at=bad_time,
                actor=CONTROLLER,
                run_id="run-0001",
                input_revision=REVISION,
                rationale="start",
            )
    with pytest.raises(ValidationError, match="name their attempt"):
        transition(
            current=AttemptState.CLAIMED,
            target=AttemptState.RUNNING,
            version=0,
            expected_version=0,
            event_id=EVENT_ID,
            at=NOW,
            actor=CONTROLLER,
            run_id="run-0001",
            task_id="lean-proof",
            input_revision=REVISION,
            rationale="start",
        )


def test_a_task_is_accepted_only_after_verifying_or_as_a_carried_pending_one() -> None:
    bare = TaskRecord(
        schema_version="1.0",
        run_id="run-0001",
        task_id="api",
        input_revision=REVISION,
        state=TaskState.PENDING,
        version=0,
        updated_at=NOW,
    )
    origin = CarriedFrom(
        run_id="run-0000",
        task_id="api",
        attempt_id="api-1",
        commit="2" * 40,
        base_commit="1" * 40,
        fingerprint="c" * 64,
        check_fingerprints={},
    )
    carried = bare.model_copy(update={"carried": origin, "accepted_commit": "2" * 40})

    def accept(record: TaskRecord) -> TaskRecord:
        return advance(
            record,
            TaskState.ACCEPTED,
            stored_version=record.version,
            actor=CONTROLLER,
            at=NOW,
            event_id=EVENT_ID,
            rationale="test",
        )[0]

    with pytest.raises(IllegalTransitionError):
        accept(bare)
    with pytest.raises(IllegalTransitionError):
        accept(bare.model_copy(update={"carried": origin}))
    assert accept(carried).state is TaskState.ACCEPTED
    for state in TaskState:
        if state not in (TaskState.PENDING, TaskState.VERIFYING):
            with pytest.raises(IllegalTransitionError):
                accept(carried.model_copy(update={"state": state}))


def _task(state: TaskState, reopened: str | None = None) -> TaskRecord:
    return TaskRecord(
        schema_version="1.0",
        run_id="run-0001",
        task_id="api",
        input_revision=REVISION,
        state=state,
        version=0,
        reopened=reopened,
        updated_at=NOW,
    )


def _move(record: TaskRecord, target: TaskState, stored: TaskRecord | None = None) -> TaskRecord:
    return advance(
        record,
        target,
        stored_version=0,
        stored=stored,
        actor=CONTROLLER,
        at=NOW,
        event_id=EVENT_ID,
        rationale="because",
    )[0]


def test_a_pending_task_moves_to_pending_only_to_set_a_new_reopen_reason() -> None:
    bare = _task(TaskState.PENDING)
    moved = _move(
        bare.model_copy(update={"reopened": "its commit conflicts"}), TaskState.PENDING, bare
    )
    assert (moved.state, moved.version, moved.reopened) == (
        TaskState.PENDING,
        1,
        "its commit conflicts",
    )


def test_a_pending_task_does_not_move_to_pending_without_a_new_reason() -> None:
    bare = _task(TaskState.PENDING)
    held = _task(TaskState.PENDING, "its commit conflicts")
    with pytest.raises(IllegalTransitionError):
        _move(bare, TaskState.PENDING, bare)
    with pytest.raises(IllegalTransitionError):
        _move(held, TaskState.PENDING, held)
    with pytest.raises(IllegalTransitionError):
        _move(held, TaskState.PENDING)


def test_a_direct_caller_of_transition_cannot_move_a_task_to_its_own_state() -> None:
    with pytest.raises(IllegalTransitionError):
        transition(
            current=TaskState.PENDING,
            target=TaskState.PENDING,
            version=0,
            expected_version=0,
            event_id=EVENT_ID,
            at=NOW,
            actor=CONTROLLER,
            run_id="run-0001",
            input_revision=REVISION,
            rationale="because",
        )


@pytest.mark.parametrize("state", [state for state in TaskState if state is not TaskState.PENDING])
def test_no_other_task_state_moves_to_itself_even_with_a_reason(state: TaskState) -> None:
    held = _task(state, "its commit conflicts")
    with pytest.raises(IllegalTransitionError):
        _move(held, state, _task(state))


def test_the_table_allows_no_move_of_a_task_to_its_own_state() -> None:
    assert all(state not in TASK_TRANSITIONS[state] for state in TaskState)
