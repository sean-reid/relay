from datetime import UTC, datetime, timedelta

import pytest

from bundle_fixture import Bundle
from relay_domain.events import Actor, ActorKind, IllegalTransitionError, StaleVersionError
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, CandidateRecord, Integration, TaskRecord
from relay_store import journal
from relay_store.local import LocalStore, StoreError

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
CONTROLLER = Actor(kind=ActorKind.CONTROLLER, id="local")
COMMIT = "1" * 40


@pytest.fixture
def run_id(store: LocalStore, bundle: Bundle) -> str:
    return store.submit(bundle.store_in(store), "key-1", OWNER, T0).run.run_id


def _task(store: LocalStore, run_id: str, task_id: str = "rust-implementation") -> TaskRecord:
    record = TaskRecord(
        schema_version="1.0",
        run_id=run_id,
        task_id=task_id,
        input_revision=store.run(run_id).input_revision,
        state=TaskState.PENDING,
        version=0,
        updated_at=T0,
    )
    store.create(record)
    return record


def _attempt(store: LocalStore, task: TaskRecord, number: int) -> AttemptRecord:
    record = AttemptRecord(
        schema_version="1.0",
        run_id=task.run_id,
        task_id=task.task_id,
        attempt_id=f"{task.task_id}-{number}",
        number=number,
        input_revision=task.input_revision,
        state=AttemptState.CLAIMED,
        version=0,
        holder="local-worker",
        fencing_token=number,
        base_commit=COMMIT,
        updated_at=T0,
    )
    store.create(record)
    return record


def _advance[R: (TaskRecord, AttemptRecord)](
    store: LocalStore, record: R, target: TaskState | AttemptState | RunState, minutes: int = 1
) -> R:
    return store.advance(
        record, target, actor=CONTROLLER, at=T0 + timedelta(minutes=minutes), rationale="because"
    )


def test_every_move_is_stored_with_its_event(store: LocalStore, run_id: str) -> None:
    run = store.advance(
        store.run(run_id), RunState.RUNNING, actor=CONTROLLER, at=T0, rationale="capacity is free"
    )
    assert (run.state, run.version) == (RunState.RUNNING, 2)
    assert store.run(run_id) == run

    task = _task(store, run_id)
    ready = _advance(store, task, TaskState.READY)
    running = _advance(store, ready.model_copy(update={"attempts": 1}), TaskState.RUNNING, 2)
    assert store.tasks(run_id) == (running,)
    assert (running.state, running.version, running.attempts) == (TaskState.RUNNING, 2, 1)

    events = store.events(run_id)
    assert [(event.entity.value, event.new_state, event.new_version) for event in events] == [
        ("run", "queued", 1),
        ("run", "running", 2),
        ("task", "ready", 1),
        ("task", "running", 2),
    ]
    assert events[-1].task_id == task.task_id


def test_a_stale_or_illegal_move_changes_nothing(store: LocalStore, run_id: str) -> None:
    task = _task(store, run_id)
    ready = _advance(store, task, TaskState.READY)
    with pytest.raises(StaleVersionError):
        _advance(store, task, TaskState.CANCELLED)
    with pytest.raises(IllegalTransitionError):
        _advance(store, ready, TaskState.ACCEPTED)
    assert store.tasks(run_id) == (ready,)
    assert len(store.events(run_id)) == 2


def test_attempts_are_listed_in_the_order_they_were_made(store: LocalStore, run_id: str) -> None:
    task = _task(store, run_id)
    for number in (2, 10, 1, 9):
        _attempt(store, task, number)
    first = store.attempts(run_id, task.task_id)[0]
    moved = _advance(store, first, AttemptState.RUNNING)
    numbers = [attempt.number for attempt in store.attempts(run_id, task.task_id)]
    assert numbers == [1, 2, 9, 10]
    assert store.attempts(run_id, task.task_id)[0] == moved
    assert store.events(run_id)[-1].attempt_id == f"{task.task_id}-1"
    assert store.attempts(run_id, "documentation") == ()


def test_a_record_is_created_once(store: LocalStore, run_id: str) -> None:
    task = _task(store, run_id)
    with pytest.raises(StoreError, match="already has a record"):
        store.create(task)
    _attempt(store, task, 1)
    with pytest.raises(StoreError, match="already has a record"):
        _attempt(store, task, 1)


def test_the_candidate_is_replaced_whole(store: LocalStore, run_id: str) -> None:
    assert store.candidate(run_id) is None
    first = CandidateRecord(schema_version="1.0", run_id=run_id, base_commit=COMMIT, head=COMMIT)
    store.save_candidate(first)
    assert store.candidate(run_id) == first
    step = Integration(
        task_id="lean-proof", attempt_id="lean-proof-1", candidate_commit="2" * 40, head="3" * 40
    )
    second = first.model_copy(update={"head": "3" * 40, "integrated": (step,)})
    store.save_candidate(second)
    assert store.candidate(run_id) == second
    assert store.workspace(run_id[:8]) == store.root / "work" / run_id


@pytest.mark.parametrize("stop", ["write_pending", "append_event", "replace_record"])
def test_a_move_stopped_at_any_step_is_rolled_forward_once(
    store: LocalStore, run_id: str, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    task = _task(store, run_id)
    original = getattr(journal, stop)

    def stopping(*args: object) -> None:
        original(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as stopped:
        stopped.setattr(journal, stop, stopping)
        with pytest.raises(KeyboardInterrupt):
            _advance(store, task, TaskState.READY)

    with pytest.raises(StaleVersionError):
        _advance(store, task, TaskState.CANCELLED, 3)
    (ready,) = store.tasks(run_id)
    assert (ready.state, ready.version) == (TaskState.READY, 1)
    running = _advance(store, ready.model_copy(update={"attempts": 1}), TaskState.RUNNING, 2)
    assert store.tasks(run_id) == (running,)
    events = [event for event in store.events(run_id) if event.task_id == task.task_id]
    assert [(event.new_state, event.new_version) for event in events] == [
        ("ready", 1),
        ("running", 2),
    ]
    assert not list(store.run_directory(run_id).rglob(journal.PENDING))


def test_recover_finishes_a_stopped_move_without_another_move(
    store: LocalStore, run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _task(store, run_id)
    with monkeypatch.context() as stopped:
        stopped.setattr(journal, "append_event", lambda *args: (_ for _ in ()).throw(SystemExit))
        with pytest.raises(SystemExit):
            _advance(store, task, TaskState.READY)
    assert store.tasks(run_id) == (task,)
    store.recover(run_id)
    (ready,) = store.tasks(run_id)
    assert ready.state is TaskState.READY
    assert [event.new_version for event in store.events(run_id) if event.task_id] == [1]
    store.recover(run_id)
    assert [event.new_version for event in store.events(run_id) if event.task_id] == [1]


def test_a_torn_last_line_is_ignored_when_read_and_cut_off_by_recovery(
    store: LocalStore, run_id: str
) -> None:
    before = store.events(run_id)
    log = store.run_directory(run_id) / "events.jsonl"
    with log.open("ab") as file:
        file.write(b'{"event_id": "7d6')
    assert store.events(run_id) == before

    store.recover(run_id)
    assert log.read_bytes().endswith(b"\n")
    task = _task(store, run_id)
    _advance(store, task, TaskState.READY)
    assert [event.new_version for event in store.events(run_id)] == [1, 1]
