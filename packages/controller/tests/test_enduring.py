"""The enduring mode: infrastructure failures retry with backoff, never end a task, and are reported."""

import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from question_support import Ticking
from slice_support import GOOD, Submit, altered, scripted

from bundle_fixture import seam
from relay_controller.enduring import (
    FIRST_BACKOFF,
    MAX_BACKOFF,
    NOTICE_REASON,
    backoff,
    not_before,
    notice_due,
    wake,
)
from relay_controller.local import _Session, carry
from relay_controller.notices import NOTICES, Notice
from relay_controller.scripted import Script, Step
from relay_domain.manifest import Task
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import TaskRecord
from relay_store.local import LocalStore

HOUR2 = timedelta(hours=2)


RETRY = altered(api=GOOD.tasks["api"] * 8)


def default_limits(run: dict[str, Any]) -> None:
    run["execution"].update(max_infrastructure_retries=2, deadline_hours=720)


class Heard:
    def __init__(self) -> None:
        self.notices: list[Notice] = []

    def notify(self, notice: Notice) -> None:
        self.notices.append(notice)


def go(
    store: LocalStore,
    run_id: str,
    clock: Ticking,
    script: Script = RETRY,
    **options: Any,
) -> RunRecord:
    return carry(*seam(store), run_id, scripted(script), clock, **options)


def api(store: LocalStore, run_id: str) -> TaskRecord:
    (found,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    return found


def interrupt_api(patched: pytest.MonkeyPatch) -> None:
    real = _Session._receive

    def receive(self: _Session, task: Task, *args: Any) -> None:
        if task.id == "api":
            raise KeyboardInterrupt
        real(self, task, *args)

    patched.setattr(_Session, "_receive", receive)


def interrupt_once(
    store: LocalStore,
    run_id: str,
    clock: Ticking,
    monkeypatch: pytest.MonkeyPatch,
    **options: Any,
) -> None:
    """Stop the controller in the middle of the next attempt at api.

    The attempt before it is settled by a restart first, which starts the backoff.
    """
    if options.get("enduring") and api_attempts(store, run_id):
        settle(store, run_id, clock, **options)
    clock.wait(HOUR2)
    with monkeypatch.context() as patched:
        interrupt_api(patched)
        with pytest.raises(KeyboardInterrupt):
            go(store, run_id, clock, **options)


def api_attempts(store: LocalStore, run_id: str) -> int:
    return len(store.attempts(run_id, "api"))


def settle(store: LocalStore, run_id: str, clock: Ticking, **options: Any) -> None:
    """Restart the controller once, so it settles the open attempt and the backoff begins."""
    clock.wait(HOUR2)
    go(store, run_id, clock, **options)


def test_backoff_doubles_from_thirty_seconds_and_stops_at_an_hour() -> None:
    waits = [backoff(count).total_seconds() for count in range(9)]
    assert waits == [0, 30, 60, 120, 240, 480, 960, 1920, 3600]
    assert backoff(1) == FIRST_BACKOFF
    assert backoff(500) == MAX_BACKOFF == timedelta(hours=1)


def test_a_notice_is_due_at_the_first_count_past_the_limit_and_at_each_doubling() -> None:
    assert [n for n in range(1, 30) if notice_due(n, 2)] == [3, 6, 12, 24]
    assert [n for n in range(1, 20) if notice_due(n, 0)] == [1, 2, 4, 8, 16]


def test_five_interruptions_in_enduring_mode_still_finish_the_task(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    for _ in range(5):
        interrupt_once(store, run_id, clock, monkeypatch, enduring=True, notifier=Heard())
    settle(store, run_id, clock, enduring=True, notifier=Heard())
    clock.wait(HOUR2)
    run = go(store, run_id, clock, enduring=True, notifier=Heard())
    assert run.state is RunState.PUBLISHING
    found = api(store, run_id)
    assert (found.state, found.infrastructure_retries) == (TaskState.ACCEPTED, 5)


def test_the_default_mode_fails_the_task_at_the_third_interruption(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    for _ in range(3):
        interrupt_once(store, run_id, clock, monkeypatch)
    clock.wait(HOUR2)
    run = go(store, run_id, clock)
    assert run.state is RunState.INCOMPLETE
    found = api(store, run_id)
    assert (found.state, found.infrastructure_retries) == (TaskState.FAILED, 3)


def interrupted_once(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, Ticking]:
    run_id, clock = submit_slice(default_limits), Ticking()
    interrupt_once(store, run_id, clock, monkeypatch, enduring=True)
    return run_id, clock


def test_a_task_is_not_started_before_its_backoff_has_passed(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = interrupted_once(store, submit_slice, monkeypatch)
    run = go(store, run_id, clock, enduring=True, notifier=Heard())
    assert run.state is RunState.RUNNING
    waiting = api(store, run_id)
    assert (waiting.state, waiting.attempts) == (TaskState.READY, 1)
    due = not_before(waiting)
    assert due == waiting.updated_at + FIRST_BACKOFF
    clock.now = due + timedelta(seconds=1)
    run = go(store, run_id, clock, enduring=True, notifier=Heard())
    assert run.state is RunState.PUBLISHING
    assert api(store, run_id).attempts == 2


def test_only_backing_off_tasks_leave_the_run_running_and_a_second_call_changes_nothing(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = interrupted_once(store, submit_slice, monkeypatch)
    first = go(store, run_id, clock, enduring=True, notifier=Heard())
    assert first.state is RunState.RUNNING

    def snapshot() -> tuple[object, ...]:
        return (
            store.run(run_id),
            store.tasks(run_id),
            [store.attempts(run_id, task.task_id) for task in store.tasks(run_id)],
            store.candidate(run_id),
            store.events(run_id),
            store.summaries([run_id]),
        )

    before = snapshot()
    clock.wait(timedelta(seconds=5))
    again = go(store, run_id, clock, enduring=True, notifier=Heard())
    assert again == first
    assert snapshot() == before


def test_wake_is_the_earliest_end_of_a_backoff_still_running(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = interrupted_once(store, submit_slice, monkeypatch)
    go(store, run_id, clock, enduring=True, notifier=Heard())
    held = store.tasks(run_id)
    due = api(store, run_id).updated_at + FIRST_BACKOFF
    assert wake(held, clock.now) == due
    assert wake(held, due) is None
    assert wake([t for t in held if t.task_id != "api"], clock.now) is None


def test_one_notice_at_the_threshold_survives_a_restart_and_the_next_comes_at_the_doubling(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    heard: list[Notice] = []

    def fresh() -> Heard:
        again = Heard()
        again.notices = heard
        return again

    for cycle in range(1, 8):
        interrupt_once(store, run_id, clock, monkeypatch, enduring=True, notifier=fresh())
        assert [n.count for n in heard] == [3, 6][: (cycle >= 4) + (cycle >= 7)]
    assert [n.count for n in heard] == [3, 6]
    assert {(n.run_id, n.task_id, n.reason) for n in heard} == {(run_id, "api", NOTICE_REASON)}
    clock.wait(HOUR2)
    go(store, run_id, clock, enduring=True, notifier=fresh())
    assert [n.count for n in heard] == [3, 6]


def test_the_default_notifier_appends_one_line_per_notice_without_the_error_text(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    crash = Step(crash=True)
    script = altered(api=(crash, crash, crash, crash, *GOOD.tasks["api"]))
    for _ in range(5):
        clock.wait(HOUR2)
        go(store, run_id, clock, script, enduring=True)
    lines = (store.scratch.root / NOTICES).read_text().splitlines()
    (line,) = [json.loads(text) for text in lines]
    assert (line["run_id"], line["task_id"], line["count"]) == (run_id, "api", 3)
    assert line["reason"] == NOTICE_REASON
    assert "scripted crash" not in json.dumps(line)
    assert datetime.fromisoformat(line["at"]).tzinfo is not None
    assert api(store, run_id).state is TaskState.ACCEPTED
