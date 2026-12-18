"""A stop lets the attempt in progress finish for a window, then sets it aside as held."""

import json
import os
import re
import signal
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from loop_harness import ANSWERED, Machine, ask
from loop_harness import machine as machine
from loop_harness import submit as submit

from relay_controller.checks import LOCAL
from relay_controller.dockerio import SandboxError
from relay_controller.orphans import Swept
from relay_controller.worker import HOST_STOPPED
from relay_domain.states import AttemptState, RunState, TaskState
from relay_gateway.admission import month_scope
from relay_worker import loop_main
from relay_worker.loop_drain import CLOSE_SECONDS, DRAIN_SECONDS, JOIN_SECONDS, draining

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


class Removed:
    """A check runner whose containers are gone once the removal has run."""

    isolated = False

    def __init__(self, removal: Removal) -> None:
        self.removal = removal

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if self.removal.calls:
            raise SandboxError("No such container")
        return LOCAL.execute(definition, tree, log)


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


def test_an_attempt_past_the_window_is_cancelled_by_the_host_and_keeps_its_spend(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    run_id = submit("one")
    stop_and_hang(machine, removal, refused)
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


def test_a_candidate_that_lands_after_the_cut_is_kept_and_checked(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    run_id = submit("one")
    stop_and_hang(machine, removal, finished)
    assert machine.run(once=False, drain_seconds=WINDOW, runner=Removed(removal)) == 0
    (attempt,) = machine.store.attempts(run_id, "api")
    assert attempt.state is AttemptState.SUBMITTED
    (task,) = [t for t in machine.store.tasks(run_id) if t.task_id == "api"]
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)
    (record,) = machine.evidence(run_id)
    assert (record["outcome"], record["ledger_nanos"]) == ("candidate", ANSWERED)

    machine.after_post = lambda call: None
    assert machine.run(once=True) == 0
    (attempt,) = machine.store.attempts(run_id, "api")
    assert attempt.state is AttemptState.ACCEPTED
    assert machine.store.run(run_id).state is RunState.PUBLISHING
    assert len(machine.evidence(run_id)) == 1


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
    assert int(found.group(1)) >= DRAIN_SECONDS + CLOSE_SECONDS


def test_a_container_that_dies_mid_attempt_leaves_its_spend_settled_once(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    run_id = submit("one")

    def killed(tree: Path, out: Path) -> int | None:
        call = machine.sandbox.calls[-1]
        model = json.loads(call["files"]["assignment.json"])["model"]
        ask(f"http://127.0.0.1:{call['gateway_port']}", call["token"], 1000, model)
        os.kill(os.getpid(), signal.SIGINT)
        assert removal.released.wait(10), "the containers were never removed"
        return 137

    machine.sandbox.behavior = killed
    assert machine.run(once=False, drain_seconds=WINDOW) == 0
    assert machine.store.attempts(run_id, "api")[-1].state is AttemptState.CANCELLED
    (cut,) = machine.evidence(run_id)
    assert cut["ledger_nanos"] == ANSWERED

    machine.sandbox.behavior = machine._behave
    assert machine.run(once=True) == 0
    records = machine.evidence(run_id)
    assert len(records) == 2
    gateway = machine.gateways[-1]
    assert gateway.ledger.allowance(month_scope("2026-11")).settled == sum(
        item["ledger_nanos"] for item in records
    )


def test_a_gateway_that_dies_ends_the_loop_without_cutting_the_finished_attempt(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    run_id = submit("one")
    machine.after_post = lambda call: machine.stop_gateway()
    assert machine.run(once=False, drain_seconds=0.05) == 3
    assert removal.calls == 0
    assert machine.evidence(run_id)[0]["outcome"] == "candidate"


def test_a_removal_that_fails_is_tried_again_and_the_attempt_is_still_held(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    run_id = submit("one")
    first = [True]

    def flaky(store: str, instance: str) -> Swept:
        if first.pop() if first else False:
            raise OSError("the engine is busy")
        return removal(store, instance)

    machine_patch = pytest.MonkeyPatch()
    machine_patch.setattr(loop_main, "remove_instance", flaky)
    try:
        stop_and_hang(machine, removal, refused)
        assert machine.run(once=False, drain_seconds=WINDOW) == 0
    finally:
        machine_patch.undo()
    assert machine.store.attempts(run_id, "api")[-1].state is AttemptState.CANCELLED
    assert any("the engine is busy" in line for line in machine.said)


def test_a_removal_that_hangs_does_not_hold_up_the_exit() -> None:
    gate = threading.Event()
    stopped = threading.Event()
    cut = threading.Event()
    stopped.set()

    def hang() -> Swept:
        gate.wait(30)
        return Swept(0, 0, 0)

    began = time.monotonic()
    with draining(stopped, 0.0, hang, lambda line: None, cut, every=0.05):
        time.sleep(0.3)
    gate.set()
    assert cut.is_set()
    assert time.monotonic() - began < JOIN_SECONDS + 2
