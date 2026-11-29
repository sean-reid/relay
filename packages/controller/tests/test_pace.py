"""The caller's pace: a carry that stops between attempts leaves the records as one call would."""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from slice_support import Submit, init_repo, scripted, show, submit_local_slice

from bundle_fixture import seam
from relay_controller.local import carry
from relay_domain.events import Event
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_store.local import LocalStore


def go(store: LocalStore, run_id: str, clock: Callable[[], datetime], **options: Any) -> RunRecord:
    return carry(*seam(store), run_id, scripted(), clock, **options)


def shape(events: tuple[Event, ...]) -> list[tuple[object, ...]]:
    return [(e.entity, e.task_id, e.attempt_id, e.prior_state, e.new_state) for e in events]


def stop_after_one(calls: list[RunRecord]) -> Callable[[RunRecord], bool]:
    def pace(run: RunRecord) -> bool:
        calls.append(run)
        return True

    return pace


def test_stopping_after_each_attempt_takes_three_calls_and_ends_as_one_call_does(
    tmp_path: Path, clock: Callable[[], datetime]
) -> None:
    whole, paced = LocalStore(tmp_path / "whole"), LocalStore(tmp_path / "paced")
    first = submit_local_slice(init_repo(tmp_path / "one"), whole)
    second = submit_local_slice(init_repo(tmp_path / "two"), paced)
    assert go(whole, first, clock).state is RunState.PUBLISHING

    asked: list[RunRecord] = []
    pace = stop_after_one(asked)
    for expected in (RunState.RUNNING, RunState.RUNNING, RunState.PUBLISHING):
        assert go(paced, second, clock, pace=pace).state is expected
        held = paced.tasks(second)
        assert all(task.state is not TaskState.RUNNING for task in held)
        assert all(task.lease is None or not task.lease.live(clock()) for task in held)
    assert len(asked) == 2

    one, other = whole.candidate(first), paced.candidate(second)
    assert one is not None
    assert other is not None
    for name in ("src/api.txt", "cli/main.txt", "docs/guide.md"):
        assert show(whole, first, f"{one.head}:{name}") == show(
            paced, second, f"{other.head}:{name}"
        )
    assert [s.task_id for s in one.integrated] == [s.task_id for s in other.integrated]
    assert [s.attempt_id for s in one.integrated] == [s.attempt_id for s in other.integrated]
    assert [(t.task_id, t.state, t.attempts) for t in whole.tasks(first)] == [
        (t.task_id, t.state, t.attempts) for t in paced.tasks(second)
    ]
    assert shape(whole.events(first)) == shape(paced.events(second))


def test_a_stop_never_falls_between_an_accepted_attempt_and_its_integration(
    store: LocalStore, submit_slice: Submit, clock: Callable[[], datetime]
) -> None:
    run_id = submit_slice()
    seen: list[int] = []

    def pace(run: RunRecord) -> bool:
        candidate = store.candidate(run_id)
        assert candidate is not None
        integrated = {step.task_id for step in candidate.integrated}
        held = store.tasks(run_id)
        assert {t.task_id for t in held if t.state is TaskState.ACCEPTED} == integrated
        assert not [t for t in held if t.state in (TaskState.RUNNING, TaskState.VERIFYING)]
        seen.append(len(integrated))
        return True

    for _ in range(3):
        go(store, run_id, clock, pace=pace)
    assert seen == [1, 2]
    assert store.run(run_id).state is RunState.PUBLISHING


def test_a_pace_that_raises_leaves_the_records_settled_and_the_next_call_finishes(
    store: LocalStore, submit_slice: Submit, clock: Callable[[], datetime]
) -> None:
    run_id = submit_slice()

    def broken(run: RunRecord) -> bool:
        raise RuntimeError("the caller failed")

    with pytest.raises(RuntimeError):
        go(store, run_id, clock, pace=broken)
    held = store.tasks(run_id)
    assert all(task.state not in (TaskState.RUNNING, TaskState.VERIFYING) for task in held)
    assert [t.state for t in held if t.task_id == "api"] == [TaskState.ACCEPTED]
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == ["api"]
    assert go(store, run_id, clock).state is RunState.PUBLISHING
    assert {t.state for t in store.tasks(run_id)} == {TaskState.ACCEPTED}
