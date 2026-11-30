"""Held time counts in every deadline the controller works out."""

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

from question_support import Ticking
from slice_support import GOOD, OWNER, T0, scripted

import relay_controller
from bundle_fixture import seam
from relay_controller.held import hold_spans, read_store
from relay_controller.local import carry
from relay_controller.notices import Notice
from relay_domain.states import RunState, TaskState
from relay_store.local import LocalStore
from relay_store.local_control import FILE, LocalControl

SOURCE = Path(relay_controller.__file__).parent
CALL = re.compile(r"\b(expired|effective_deadline|waited)\(")


class Heard:
    def __init__(self) -> None:
        self.notices: list[Notice] = []

    def notify(self, notice: Notice) -> None:
        self.notices.append(notice)


def go(store: LocalStore, run_id: str, clock: Ticking, **options: Any) -> Any:
    return carry(
        *seam(store), run_id, scripted(GOOD), clock, control=LocalControl(store), **options
    )


def test_no_deadline_function_is_called_outside_the_helper() -> None:
    callers = [
        f"{path.name}:{number}"
        for path in sorted(SOURCE.glob("*.py"))
        if path.name != "held.py"
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if CALL.search(line)
    ]
    assert callers == []


def test_a_run_carries_on_when_the_store_was_paused_through_its_deadline(
    store: LocalStore, submit_slice: Any
) -> None:
    run_id, clock, control = submit_slice(), Ticking(), LocalControl(store)
    control.set_store(True, OWNER, T0 + timedelta(hours=1))
    control.set_store(False, OWNER, T0 + timedelta(hours=30))
    clock.now = T0 + timedelta(hours=31)
    assert go(store, run_id, clock).state is RunState.PUBLISHING
    assert {t.state for t in store.tasks(run_id)} == {TaskState.ACCEPTED}


def test_the_same_run_is_stopped_when_the_store_was_never_paused(
    store: LocalStore, submit_slice: Any
) -> None:
    run_id, clock = submit_slice(), Ticking()
    clock.now = T0 + timedelta(hours=31)
    assert go(store, run_id, clock).state is RunState.FAILED


def test_spans_are_the_runs_own_then_the_stores(store: LocalStore, submit_slice: Any) -> None:
    run_id, control = submit_slice(), LocalControl(store)
    control.set_store(True, OWNER, T0 + timedelta(hours=1))
    control.set_store(False, OWNER, T0 + timedelta(hours=2))
    held = hold_spans(store, run_id, read_store(control), T0 + timedelta(hours=3))
    assert held.spans == ((T0 + timedelta(hours=1), T0 + timedelta(hours=2)),)
    assert not held.damaged


def test_a_damaged_store_control_holds_the_run_from_now_and_is_said_once(
    store: LocalStore, submit_slice: Any
) -> None:
    run_id, clock = submit_slice(), Ticking()
    clock.now = T0 + timedelta(hours=31)
    (store.root / FILE).write_text("{not json")
    assert read_store(LocalControl(store)) is None
    now = clock()
    held = hold_spans(store, run_id, None, now)
    assert held.damaged
    assert held.spans == ((now, None),)
    heard = Heard()
    assert go(store, run_id, clock, notifier=heard).state is RunState.QUEUED
    assert not store.tasks(run_id)
    assert [notice.run_id for notice in heard.notices] == [""]
