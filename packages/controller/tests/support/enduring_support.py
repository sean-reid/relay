"""Shared setup for the tests of the enduring mode."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from slice_support import GOOD, altered, scripted

from bundle_fixture import seam
from relay_controller.local import _Session, carry
from relay_controller.notices import Notice
from relay_controller.scripted import Script
from relay_domain.manifest import Task
from relay_domain.runs import RunRecord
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
    clock: Callable[[], datetime],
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
