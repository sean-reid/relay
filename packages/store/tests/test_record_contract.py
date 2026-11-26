import pytest

from bundle_fixture import COMMIT, Bundle
from records_fixture import (
    CONTROLLER,
    T0,
    make_attempt,
    make_task,
    move,
    submit_run,
)
from relay_domain.events import IllegalTransitionError, StaleVersionError
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import CandidateRecord, Integration
from relay_store.errors import StoreError
from relay_store.records import Records


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


def test_every_move_is_stored_with_its_event(records: Records, run_id: str) -> None:
    run = records.advance(
        records.run(run_id), RunState.RUNNING, actor=CONTROLLER, at=T0, rationale="capacity is free"
    )
    assert (run.state, run.version) == (RunState.RUNNING, 2)
    assert records.run(run_id) == run

    task = make_task(records, run_id)
    ready = move(records, task, TaskState.READY)
    running = move(records, ready.model_copy(update={"attempts": 1}), TaskState.RUNNING, 2)
    assert records.tasks(run_id) == (running,)
    assert (running.state, running.version, running.attempts) == (TaskState.RUNNING, 2, 1)

    events = records.events(run_id)
    assert [(event.entity.value, event.new_state, event.new_version) for event in events] == [
        ("run", "queued", 1),
        ("run", "running", 2),
        ("task", "ready", 1),
        ("task", "running", 2),
    ]
    assert events[-1].task_id == task.task_id


def test_a_stale_or_illegal_move_changes_nothing(records: Records, run_id: str) -> None:
    task = make_task(records, run_id)
    ready = move(records, task, TaskState.READY)
    with pytest.raises(StaleVersionError):
        move(records, task, TaskState.CANCELLED)
    with pytest.raises(IllegalTransitionError):
        move(records, ready, TaskState.ACCEPTED)
    assert records.tasks(run_id) == (ready,)
    assert len(records.events(run_id)) == 2


def test_attempts_are_listed_in_the_order_they_were_made(records: Records, run_id: str) -> None:
    task = make_task(records, run_id)
    for number in (2, 10, 1, 9):
        make_attempt(records, task, number)
    first = records.attempts(run_id, task.task_id)[0]
    moved = move(records, first, AttemptState.RUNNING)
    numbers = [attempt.number for attempt in records.attempts(run_id, task.task_id)]
    assert numbers == [1, 2, 9, 10]
    assert records.attempts(run_id, task.task_id)[0] == moved
    assert records.events(run_id)[-1].attempt_id == f"{task.task_id}-1"
    assert records.attempts(run_id, "documentation") == ()


def test_a_record_is_created_once(records: Records, run_id: str) -> None:
    task = make_task(records, run_id)
    with pytest.raises(StoreError, match="already has a record"):
        records.create(task)
    make_attempt(records, task, 1)
    with pytest.raises(StoreError, match="already has a record"):
        make_attempt(records, task, 1)


def test_the_candidate_is_replaced_whole(records: Records, run_id: str) -> None:
    assert records.candidate(run_id) is None
    first = CandidateRecord(schema_version="1.0", run_id=run_id, base_commit=COMMIT, head=COMMIT)
    records.save_candidate(first)
    assert records.candidate(run_id) == first
    step = Integration(
        task_id="lean-proof", attempt_id="lean-proof-1", candidate_commit="2" * 40, head="3" * 40
    )
    second = first.model_copy(update={"head": "3" * 40, "integrated": (step,)})
    records.save_candidate(second)
    assert records.candidate(run_id) == second
