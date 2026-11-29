"""What the enduring mode reads to decide a backoff, and the branches that decide it."""

import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from enduring_support import HOUR2, Heard, default_limits, go, interrupt_api
from question_support import Ticking
from slice_support import Submit, scripted

from bundle_fixture import seam
from relay_controller.candidate_scan import CandidateScan
from relay_controller.enduring import failed_for_infrastructure, wake
from relay_controller.local import _Session, carry
from relay_domain.states import RunState, TaskState
from relay_store.local import LocalStore

DECIDING = ("_startable", "wake", "<listcomp>")


def counting(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the name of each function that reads a task's attempts."""
    callers: list[str] = []
    real = LocalStore.attempts

    def attempts(self: LocalStore, run_id: str, task_id: str) -> Any:
        callers.append(sys._getframe(1).f_code.co_name)
        return real(self, run_id, task_id)

    monkeypatch.setattr(LocalStore, "attempts", attempts)
    return callers


def deciding(callers: list[str]) -> int:
    return sum(name in DECIDING for name in callers)


def test_a_run_with_no_infrastructure_failure_reads_no_attempts_to_decide_a_backoff(
    store: LocalStore,
    submit_slice: Submit,
    clock: Callable[[], datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = submit_slice(default_limits)
    callers = counting(monkeypatch)
    run = go(store, run_id, clock, enduring=True, pace=lambda run: True)
    assert run.state is RunState.RUNNING
    assert wake(store, run_id, clock()) is None
    assert go(store, run_id, clock, enduring=True).state is RunState.PUBLISHING
    assert deciding(callers) == 0


def test_one_infrastructure_failure_reads_one_tasks_attempts(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    clock.wait(HOUR2)
    with monkeypatch.context() as patched:
        interrupt_api(patched)
        with pytest.raises(KeyboardInterrupt):
            go(store, run_id, clock, enduring=True)
    clock.wait(HOUR2)
    go(store, run_id, clock, enduring=True)
    callers = counting(monkeypatch)
    assert wake(store, run_id, clock()) is not None
    assert deciding(callers) == 1


def test_the_branches_of_failed_for_infrastructure(
    store: LocalStore, submit_slice: Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    clock.wait(HOUR2)
    with monkeypatch.context() as patched:
        interrupt_api(patched)
        with pytest.raises(KeyboardInterrupt):
            go(store, run_id, clock, enduring=True)
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    attempts = store.attempts(run_id, "api")
    assert task.attempts == 1
    assert not failed_for_infrastructure(task, attempts)
    assert failed_for_infrastructure(task.model_copy(update={"attempts": 2}), attempts)
    assert not failed_for_infrastructure(task.model_copy(update={"attempts": 0}), attempts)
    assert failed_for_infrastructure(task, ())


@pytest.mark.parametrize("enduring", [False, True])
def test_a_rejection_for_infrastructure_that_a_crash_left_open_is_settled_by_the_mode(
    store: LocalStore,
    submit_slice: Submit,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enduring: bool,
) -> None:
    scan = CandidateScan((str(tmp_path / "absent"),))
    run_id, clock = submit_slice(default_limits), Ticking()
    options: dict[str, Any] = {"candidate_scan": scan, "enduring": enduring, "notifier": Heard()}
    with monkeypatch.context() as patched:

        def stop(self: _Session, *args: Any, **kwargs: Any) -> None:
            raise KeyboardInterrupt

        patched.setattr(_Session, "_unfit", stop)
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, scripted(), clock, **options)
    (open_task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert open_task.state is TaskState.VERIFYING
    carry(*seam(store), run_id, scripted(), clock, **options)
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    if enduring:
        assert (task.state, task.infrastructure_retries) == (TaskState.READY, 1)
        assert store.questions(run_id) == ()
    else:
        assert task.state is TaskState.BLOCKED
        assert [q.task_id for q in store.questions(run_id)].count("api") == 1
