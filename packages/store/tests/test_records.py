import pytest

from bundle_fixture import Bundle
from records_fixture import make_task, move, submit_run
from relay_domain.events import StaleVersionError
from relay_domain.states import TaskState
from relay_store import journal
from relay_store.local import LocalStore


@pytest.fixture
def run_id(store: LocalStore, bundle: Bundle) -> str:
    return submit_run(store, bundle)


@pytest.mark.parametrize("stop", ["write_pending", "append_event", "replace_record"])
def test_a_move_stopped_at_any_step_is_rolled_forward_once(
    store: LocalStore, run_id: str, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    task = make_task(store, run_id)
    original = getattr(journal, stop)

    def stopping(*args: object) -> None:
        original(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as stopped:
        stopped.setattr(journal, stop, stopping)
        with pytest.raises(KeyboardInterrupt):
            move(store, task, TaskState.READY)

    with pytest.raises(StaleVersionError):
        move(store, task, TaskState.CANCELLED, 3)
    (ready,) = store.tasks(run_id)
    assert (ready.state, ready.version) == (TaskState.READY, 1)
    running = move(store, ready.model_copy(update={"attempts": 1}), TaskState.RUNNING, 2)
    assert store.tasks(run_id) == (running,)
    events = [event for event in store.events(run_id) if event.task_id == task.task_id]
    assert [(event.new_state, event.new_version) for event in events] == [
        ("ready", 1),
        ("running", 2),
    ]
    assert not list(store.scratch.run_directory(run_id).rglob(journal.PENDING))


def test_recover_finishes_a_stopped_move_without_another_move(
    store: LocalStore, run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = make_task(store, run_id)
    with monkeypatch.context() as stopped:
        stopped.setattr(journal, "append_event", lambda *args: (_ for _ in ()).throw(SystemExit))
        with pytest.raises(SystemExit):
            move(store, task, TaskState.READY)
    assert store.tasks(run_id) == (task,)
    store.scratch.recover(run_id)
    (ready,) = store.tasks(run_id)
    assert ready.state is TaskState.READY
    assert [event.new_version for event in store.events(run_id) if event.task_id] == [1]
    store.scratch.recover(run_id)
    assert [event.new_version for event in store.events(run_id) if event.task_id] == [1]


def test_a_torn_last_line_is_ignored_when_read_and_cut_off_by_recovery(
    store: LocalStore, run_id: str
) -> None:
    before = store.events(run_id)
    log = store.scratch.run_directory(run_id) / "events.jsonl"
    with log.open("ab") as file:
        file.write(b'{"event_id": "7d6')
    assert store.events(run_id) == before

    store.scratch.recover(run_id)
    assert log.read_bytes().endswith(b"\n")
    task = make_task(store, run_id)
    move(store, task, TaskState.READY)
    assert [event.new_version for event in store.events(run_id)] == [1, 1]


def test_a_workspace_sits_under_the_work_directory(store: LocalStore, run_id: str) -> None:
    assert store.scratch.workspace(run_id) == store.root / "work" / run_id
