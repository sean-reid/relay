"""A stop lets the attempt in progress finish for a window, then sets it aside as held."""

import os
import re
import signal
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from loop_harness import ANSWERED, Machine
from loop_harness import machine as machine
from loop_harness import submit as submit

from relay_controller.dockerio import SandboxError
from relay_controller.orphans import Swept
from relay_controller.worker import HOST_STOPPED
from relay_domain.states import AttemptState, RunState, TaskState
from relay_worker import loop_main
from relay_worker.loop_drain import DRAIN_SECONDS

WINDOW = 0.3


class Removal:
    """Stands in for removing the containers: it frees the sandbox call it was holding."""

    def __init__(self) -> None:
        self.calls = 0
        self.released = threading.Event()

    def __call__(self, store: str, instance: str) -> Swept:
        self.calls += 1
        self.released.set()
        return Swept(1, 1, 0)


@pytest.fixture
def removal(monkeypatch: pytest.MonkeyPatch) -> Removal:
    found = Removal()
    monkeypatch.setattr(loop_main, "remove_instance", found)
    return found


def stop_and_hang(machine: Machine, removal: Removal, ending: Callable[[], None]) -> None:
    def hook(call: dict[str, Any]) -> None:
        os.kill(os.getpid(), signal.SIGINT)
        assert removal.released.wait(10), "the containers were never removed"
        ending()

    machine.after_post = hook


def refused() -> None:
    raise SandboxError("No such container")


def finished() -> None:
    return None


@pytest.mark.parametrize("ending", [refused, finished], ids=["docker error", "candidate"])
def test_an_attempt_past_the_window_is_cancelled_by_the_host_and_keeps_its_spend(
    machine: Machine, submit: Callable[..., str], removal: Removal, ending: Callable[[], None]
) -> None:
    run_id = submit("one")
    stop_and_hang(machine, removal, ending)
    assert machine.run(once=False, drain_seconds=WINDOW) == 0
    (attempt,) = machine.store.attempts(run_id, "api")
    assert attempt.state is AttemptState.CANCELLED
    assert attempt.detail == HOST_STOPPED
    (task,) = [t for t in machine.store.tasks(run_id) if t.task_id == "api"]
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)
    assert machine.store.run(run_id).state is not RunState.PUBLISHING
    (record,) = machine.evidence(run_id)
    assert record["ledger_nanos"] == ANSWERED
    assert any("containers are removed" in line for line in machine.said)


def test_an_attempt_that_finishes_inside_the_window_is_left_alone(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    run_id = submit("one")
    machine.after_post = lambda call: os.kill(os.getpid(), signal.SIGINT)
    assert machine.run(once=False, drain_seconds=30) == 0
    assert removal.calls == 0
    assert machine.store.attempts(run_id, "api")[-1].state is AttemptState.ACCEPTED


def test_a_stop_while_nothing_runs_removes_nothing(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    submit("one")
    assert machine.run(once=True, drain_seconds=WINDOW) == 0
    assert removal.calls == 0


def test_the_window_leaves_the_unit_time_to_close_the_loop_after_the_cut() -> None:
    unit = Path(__file__).resolve().parents[3] / "infra" / "worker" / "relay-worker.service"
    found = re.search(r"^TimeoutStopSec=(\d+)$", unit.read_text(), re.M)
    assert found is not None
    assert int(found.group(1)) >= DRAIN_SECONDS + 300
