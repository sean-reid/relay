"""A controller stopped at any step of splitting a carried task goes on from there when it restarts."""

from collections.abc import Callable
from typing import Any

import pytest
from carry_split_support import JOIN_FAILS, split_again, split_first
from carry_support import Clock, work
from carry_support import backend as backend
from control_support import playing
from slice_support import PLANNED

from relay_controller.local import _Session
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.backend import Backend
from repo_fixture import Repo

SUBS = ("api-reach", "api-state", "api-join")


def after_create(
    backend: Backend, monkeypatch: pytest.MonkeyPatch, wanted: Callable[[Any], bool]
) -> None:
    real = backend.records.create

    def create(record: Any) -> None:
        real(record)
        if wanted(record):
            raise KeyboardInterrupt

    monkeypatch.setattr(backend.records, "create", create)


def after_move(monkeypatch: pytest.MonkeyPatch, wanted: Callable[[Any, Any], bool]) -> None:
    real = _Session._move

    def move(self: _Session, record: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
        moved = real(self, record, target, *args, **kwargs)
        if wanted(moved, target):
            raise KeyboardInterrupt
        return moved

    monkeypatch.setattr(_Session, "_move", move)


def attempt_created(record: Any) -> bool:
    return isinstance(record, AttemptRecord) and record.task_id == "api"


def sub_created(name: str) -> Callable[[Any], bool]:
    return lambda record: isinstance(record, TaskRecord) and record.task_id == name


def attempt_moved(state: AttemptState) -> Callable[[Any, Any], bool]:
    return lambda moved, target: (
        isinstance(moved, AttemptRecord) and moved.task_id == "api" and target is state
    )


def task_moved(name: str, state: TaskState) -> Callable[[Any, Any], bool]:
    return lambda moved, target: (
        isinstance(moved, TaskRecord) and moved.task_id == name and target is state
    )


def after_integrating(monkeypatch: pytest.MonkeyPatch) -> None:
    real = _Session._integrate_step

    def integrate(self: _Session, *args: Any, **kwargs: Any) -> None:
        real(self, *args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(_Session, "_integrate_step", integrate)


POINTS: dict[str, Callable[[Backend, pytest.MonkeyPatch], None]] = {
    "attempt created": lambda b, m: after_create(b, m, attempt_created),
    "attempt running": lambda b, m: after_move(m, attempt_moved(AttemptState.RUNNING)),
    "attempt submitted": lambda b, m: after_move(m, attempt_moved(AttemptState.SUBMITTED)),
    "attempt accepted": lambda b, m: after_move(m, attempt_moved(AttemptState.ACCEPTED)),
    "first sub-task created": lambda b, m: after_create(b, m, sub_created("api-reach")),
    "second sub-task created": lambda b, m: after_create(b, m, sub_created("api-state")),
    "last sub-task created": lambda b, m: after_create(b, m, sub_created("api-join")),
    "parent split": lambda b, m: after_move(m, task_moved("api", TaskState.SPLITTING)),
    "first piece integrated": lambda b, m: after_integrating(m),
    "first piece accepted": lambda b, m: after_move(m, task_moved("api-reach", TaskState.ACCEPTED)),
    "second piece accepted": lambda b, m: after_move(
        m, task_moved("api-state", TaskState.ACCEPTED)
    ),
}


@pytest.mark.parametrize("point", list(POINTS))
def test_a_run_stopped_while_it_adopts_a_carried_split_finishes_when_it_restarts(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    earlier = split_first(backend, repo, clock, JOIN_FAILS)
    run_id = split_again(backend, repo, earlier)
    with monkeypatch.context() as stopped:
        POINTS[point](backend, stopped)
        with pytest.raises(KeyboardInterrupt):
            work(backend, run_id, clock, playing([], PLANNED))

    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, PLANNED))

    assert done.state is RunState.PUBLISHING
    assert seen == ["api-join-1", "guide-1"]
    (planning,) = backend.records.attempts(run_id, "api")
    assert planning.state is AttemptState.ACCEPTED
    names = [task.task_id for task in backend.records.tasks(run_id)]
    assert sorted(names) == sorted(["api", "guide", *SUBS])
    for name in ("api-reach", "api-state"):
        assert not backend.records.attempts(run_id, name)
