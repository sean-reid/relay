"""A stop lets the attempt in progress finish for a window, then sets it aside as held."""

import contextlib
import json
import os
import re
import signal
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from drain_support import WINDOW, Removal, Removed, finished, refused, stop_and_hang
from drain_support import removal as removal
from loop_harness import ANSWERED, Machine, ask
from loop_harness import machine as machine
from loop_harness import submit as submit

from relay_controller.orphans import Swept
from relay_controller.worker import HOST_STOPPED
from relay_domain.states import AttemptState, RunState, TaskState
from relay_gateway.admission import month_scope
from relay_worker import loop_main
from relay_worker.loop_drain import CLOSE_SECONDS, DRAIN_SECONDS, JOIN_SECONDS, draining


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


def test_a_crash_during_a_host_stop_keeps_its_error_in_the_evidence(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    run_id = submit("one")

    def crash() -> None:
        raise ValueError("the parser gave up")

    stop_and_hang(machine, removal, crash)
    assert machine.run(once=False, drain_seconds=WINDOW) == 0
    (record,) = machine.evidence(run_id)
    assert record["outcome"] == "interrupted"
    assert record["detail"] == "the attempt was interrupted: ValueError: the parser gave up"


def test_a_long_error_during_a_host_stop_is_cut_to_500_characters(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    run_id = submit("one")

    def crash() -> None:
        raise ValueError("x" * 900)

    stop_and_hang(machine, removal, crash)
    assert machine.run(once=False, drain_seconds=WINDOW) == 0
    (record,) = machine.evidence(run_id)
    assert len(record["detail"]) == 500
    assert record["detail"].startswith("the attempt was interrupted: ValueError: xxx")


def test_a_signal_during_a_host_stop_keeps_the_plain_detail(
    machine: Machine, submit: Callable[..., str], removal: Removal
) -> None:
    run_id = submit("one")

    def signalled() -> None:
        raise KeyboardInterrupt

    stop_and_hang(machine, removal, signalled)
    machine.run(once=False, drain_seconds=WINDOW)
    (record,) = machine.evidence(run_id)
    assert (record["outcome"], record["detail"]) == ("interrupted", "the attempt was interrupted")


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
    machine: Machine,
    submit: Callable[..., str],
    removal: Removal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ended: list[str] = []

    def noting(name: str) -> None:
        real = getattr(loop_main, name)

        @contextlib.contextmanager
        def noted(*args: Any, **options: Any) -> Iterator[Any]:
            with real(*args, **options) as found:
                yield found
            ended.append(name)

        monkeypatch.setattr(loop_main, name, noted)

    noting("draining")
    noting("serving")
    run_id = submit("one")
    machine.after_post = lambda call: machine.stop_gateway()
    assert machine.run(once=False) == 3
    assert removal.calls == 0
    assert ended == ["draining", "serving"], "the gateway's shutdown is on the drain window"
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
