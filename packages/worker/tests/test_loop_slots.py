"""The worker's loop with two slots: attempts overlap on one gateway, a stop and a release reach
every slot, and the spend of both lands once."""

import os
import signal
import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from drain_support import WINDOW, Removal, refused
from drain_support import removal as removal
from loop_cycles import MIDMONTH, SMALL_ROUTES, mid_machine, mid_submitter
from loop_harness import Machine
from loop_harness import machine as machine
from loop_harness import submit as submit
from loop_harness import two_runs as two_runs

from relay_controller.admission import Capacity
from relay_controller.worker import HOST_STOPPED
from relay_domain.states import AttemptState
from relay_gateway.admission import month_scope
from relay_gateway.fake_provider import FakeUpstream
from relay_store.local import LocalStore
from relay_worker.host_update import RUN_DIRECTORY_VARIABLE
from relay_worker.main import main
from relay_worker.release_hold import CHECK_EVERY

LIMIT = 30.0
ROOM = Capacity(float("inf"), float("inf"), float("inf"), 2)


@pytest.fixture(autouse=True)
def room(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("relay_controller.loop.capacity_of_machine", lambda *a, **k: lambda: ROOM)


def meeting(machine: Machine, count: int) -> Callable[[dict[str, Any]], None]:
    barrier = threading.Barrier(count, timeout=LIMIT)

    def meet(call: dict[str, Any]) -> None:
        barrier.wait()

    return meet


def test_two_attempts_overlap_and_their_spend_lands_once_each(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    machine.before_post = meeting(machine, 2)
    assert machine.run(max_concurrent=2) == 0
    assert sorted(machine.worked()) == sorted(two_runs)
    per_run = [machine.evidence(run_id) for run_id in two_runs]
    assert [len(found) for found in per_run] == [1, 1]
    records = [item for found in per_run for item in found]
    gateway = machine.gateways[-1]
    assert gateway.ledger.allowance(month_scope("2026-11")).settled == sum(
        item["ledger_nanos"] for item in records
    )
    tokens = [call["token"] for call in machine.sandbox.calls]
    assert len(set(tokens)) == 2


def test_a_stop_cuts_every_running_attempt_and_keeps_both_spends(
    machine: Machine, two_runs: tuple[str, str], removal: Removal
) -> None:
    barrier = threading.Barrier(2, timeout=LIMIT)
    first = threading.Event()

    def hang(call: dict[str, Any]) -> None:
        barrier.wait()
        if not first.is_set():
            first.set()
            os.kill(os.getpid(), signal.SIGINT)
        assert removal.released.wait(10), "the containers were never removed"
        refused()

    machine.after_post = hang
    assert machine.run(once=False, drain_seconds=WINDOW, max_concurrent=2) == 0
    for run_id in two_runs:
        (attempt,) = machine.store.attempts(run_id, "api")
        assert attempt.state is AttemptState.CANCELLED
        assert attempt.detail == HOST_STOPPED
        (record,) = machine.evidence(run_id)
        assert record["ledger_nanos"] > 0
        assert (record["outcome"], record["detail"]) == (
            "interrupted",
            "the attempt was interrupted: SandboxError: No such container",
        )
    assert removal.calls >= 1


def test_a_sigterm_cuts_every_running_attempt_as_stopped_by_the_host(
    machine: Machine, two_runs: tuple[str, str], removal: Removal, monkeypatch: pytest.MonkeyPatch
) -> None:
    def terminate(number: int, frame: Any) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, terminate)
    barrier = threading.Barrier(2, timeout=LIMIT)
    first = threading.Event()

    def hang(call: dict[str, Any]) -> None:
        barrier.wait()
        if not first.is_set():
            first.set()
            os.kill(os.getpid(), signal.SIGTERM)
        assert removal.released.wait(10), "the containers were never removed"
        refused()

    machine.after_post = hang
    try:
        assert machine.run(once=False, drain_seconds=LIMIT, max_concurrent=2) == 130
    finally:
        signal.signal(signal.SIGTERM, previous)
    for run_id in two_runs:
        (attempt,) = machine.store.attempts(run_id, "api")
        assert attempt.state is AttemptState.CANCELLED
        assert attempt.detail == HOST_STOPPED
        (task,) = [t for t in machine.store.tasks(run_id) if t.task_id == "api"]
        assert task.infrastructure_retries == 0
        (record,) = machine.evidence(run_id)
        assert (record["outcome"], record["detail"]) == (
            "interrupted",
            "the attempt was interrupted: SandboxError: No such container",
        )


@pytest.fixture
def updated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "updated"
    directory.mkdir()
    for kind in ("os", "code"):
        (directory / f"update-{kind}.result").write_text("ok\n")
    monkeypatch.setenv(RUN_DIRECTORY_VARIABLE, str(directory))


def test_a_new_release_lets_both_running_attempts_finish_and_admits_no_third(
    store: LocalStore,
    upstream: tuple[FakeUpstream, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    updated: None,
) -> None:
    machine = mid_machine(store, upstream, monkeypatch)
    submit = mid_submitter(tmp_path, store)
    runs = [submit("one"), submit("two"), submit("three")]
    parameter = {"value": "v1"}
    barrier = threading.Barrier(2, timeout=LIMIT)

    def flip(call: dict[str, Any]) -> None:
        barrier.wait()
        parameter["value"] = "v2"
        machine.clock.jump(CHECK_EVERY)

    machine.before_post = flip
    status = machine.run(
        once=False,
        exit_when_idle=120.0,
        monotonic=lambda: (machine.clock.now - MIDMONTH).total_seconds(),
        routes=SMALL_ROUTES,
        read_release=lambda: parameter["value"],
        running={"v1"},
        max_concurrent=2,
    )
    assert status == 10
    worked = machine.worked()
    assert len(worked) == 2
    (waiting,) = set(runs) - set(worked)
    assert not store.attempts(waiting, "api")
    for run_id in worked:
        (attempt,) = store.attempts(run_id, "api")
        assert attempt.state is not AttemptState.CANCELLED
    assert machine.clock.now - MIDMONTH >= timedelta(0)


def test_the_command_passes_the_slot_count_on_and_defaults_to_two(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[int] = []

    def work(backend: Any, **options: Any) -> int:
        seen.append(options["max_concurrent"])
        return 0

    monkeypatch.setattr("relay_worker.main.work_loop", work)
    monkeypatch.setattr("relay_worker.main.open_backend", lambda store: None)
    base = ["loop", "--store", str(tmp_path), "--month-limit-usd", "50"]
    assert main(base) == 0
    assert main([*base, "--max-concurrent", "5"]) == 0
    assert seen == [2, 5]
    with pytest.raises(SystemExit):
        main([*base, "--max-concurrent", "0"])


def test_the_gateway_and_the_loop_share_one_ceiling(
    machine: Machine, two_runs: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay_worker import loop_main

    ceilings: list[Callable[[], int]] = []
    run_loop = vars(loop_main)["run_loop"]

    def spied(*args: Any, **named: Any) -> int:
        ceilings.append(named["slot_ceiling"])
        return int(run_loop(*args, **named))

    monkeypatch.setattr(loop_main, "run_loop", spied)
    seen: list[int] = []
    limited = threading.Event()

    def hit(call: dict[str, Any]) -> None:
        if not limited.is_set():
            limited.set()
            machine.gateways[-1].gateway.rate_limited()
        seen.append(ceilings[0]())

    machine.before_post = hit
    assert machine.run(max_concurrent=2) == 0
    assert seen == [1, 1]


def test_a_ceiling_of_one_keeps_two_attempts_from_overlapping(
    machine: Machine, two_runs: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay_worker import loop_main

    run_loop = vars(loop_main)["run_loop"]
    monkeypatch.setattr(
        loop_main, "run_loop", lambda *a, **k: run_loop(*a, **{**k, "slot_ceiling": lambda: 1})
    )
    lock = threading.Lock()
    running = {"now": 0, "most": 0}

    def enter(call: dict[str, Any]) -> None:
        with lock:
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])

    def leave(call: dict[str, Any]) -> None:
        with lock:
            running["now"] -= 1

    machine.before_post, machine.after_post = enter, leave
    assert machine.run(max_concurrent=2) == 0
    assert running["most"] == 1
    assert sorted(machine.worked()) == sorted(two_runs)
