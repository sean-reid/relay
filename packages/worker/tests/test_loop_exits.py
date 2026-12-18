"""relay-worker loop: what refuses it, what stops it, and what each signal does to an attempt."""

import fcntl
import os
import signal
from collections.abc import Callable, Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from loop_harness import ANSWERED, Machine, states
from loop_harness import machine as machine
from loop_harness import submit as submit
from loop_harness import two_runs as two_runs

import relay_worker.main as worker_main
from relay_domain.states import AttemptState, RunState
from relay_gateway.admission import month_scope
from relay_store.local import LocalStore
from relay_worker.run import RefusedError


@pytest.fixture
def terminate_handler() -> Iterator[None]:
    """The handler relay-worker installs for SIGTERM around every command."""
    before = signal.signal(signal.SIGTERM, worker_main._terminate)
    yield
    signal.signal(signal.SIGTERM, before)


def test_a_loop_refuses_to_start_while_a_manual_run_holds_the_lock(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    version = machine.store.run(run_id).version
    with (machine.store.root / "worker.lock").open("ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(RefusedError, match="another relay-worker is already working in"):
            machine.run()
    assert "sweep" not in machine.order
    assert machine.gateways == []
    assert machine.store.run(run_id).version == version


def test_a_manual_run_and_a_second_loop_are_refused_while_the_loop_works(
    machine: Machine,
    two_runs: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("relay_worker.run.available", lambda: True)
    first, second = two_runs
    refusals: list[object] = []

    def try_others(call: dict[str, Any]) -> None:
        argv = ["run", second, "--store", str(machine.store.root), "--month-limit-usd", "5"]
        refusals.append(worker_main.main(argv))
        with pytest.raises(RefusedError) as other:
            machine.run()
        refusals.append(str(other.value))

    machine.before_post = try_others
    assert machine.run() == 0
    root = machine.store.root
    assert refusals[0] == 2
    assert refusals[1] == f"another relay-worker is already working in {root}"
    assert f"another relay-worker is already working in {root}" in capsys.readouterr().err
    assert states(machine, first, second) == [RunState.PUBLISHING, RunState.PUBLISHING]


@pytest.mark.parametrize("relay", [False, True])
def test_a_dead_gateway_ends_the_loop_with_one_line_and_a_nonzero_status(
    machine: Machine, two_runs: tuple[str, str], relay: bool
) -> None:
    machine.after_post = lambda call: machine.stop_gateway(relay)
    assert machine.run(once=False) == 3
    assert machine.said[-1] == "the gateway stopped serving; start the loop again"
    (first,) = machine.worked()
    assert machine.evidence(first)[0]["outcome"] == "candidate"
    assert states(machine, *two_runs).count(RunState.QUEUED) == 1


def test_the_first_interrupt_lets_the_attempt_finish_and_stops_before_the_next(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    before = signal.getsignal(signal.SIGINT)
    machine.after_post = lambda call: os.kill(os.getpid(), signal.SIGINT)
    assert machine.run(once=False) == 0
    (first,) = machine.worked()
    assert machine.store.run(first).state is RunState.PUBLISHING
    assert machine.evidence(first)[0]["outcome"] == "candidate"
    assert machine.store.attempts(first, "api")[-1].state is AttemptState.ACCEPTED
    assert states(machine, *two_runs).count(RunState.QUEUED) == 1
    assert signal.getsignal(signal.SIGINT) is before


def test_a_second_interrupt_stops_the_attempt_with_its_real_spend_and_exits_130(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    def twice(call: dict[str, Any]) -> None:
        os.kill(os.getpid(), signal.SIGINT)
        os.kill(os.getpid(), signal.SIGINT)

    machine.after_post = twice
    assert machine.run(once=False) == 130
    (first,) = machine.worked()
    (record,) = machine.evidence(first)
    assert (record["outcome"], record["ledger_nanos"]) == ("interrupted", ANSWERED)
    assert machine.said[-1] == "interrupted; start the loop again to resume"
    assert states(machine, *two_runs).count(RunState.QUEUED) == 1


def test_sigterm_interrupts_the_attempt_and_a_restart_finishes_the_run_counting_the_spend_once(
    machine: Machine, submit: Callable[..., str], terminate_handler: None
) -> None:
    run_id = submit("one")
    machine.after_post = lambda call: os.kill(os.getpid(), signal.SIGTERM)
    assert machine.run(once=False) == 130
    (record,) = machine.evidence(run_id)
    assert (record["outcome"], record["detail"]) == ("interrupted", "the attempt was interrupted")
    assert record["ledger_nanos"] == ANSWERED
    assert machine.store.attempts(run_id, "api")[-1].state is AttemptState.RUNNING

    machine.after_post = lambda call: None
    assert machine.run(once=True) == 0
    machine.clock.jump(timedelta(minutes=5))
    assert machine.run(once=True) == 0
    assert machine.store.run(run_id).state is RunState.PUBLISHING
    records = machine.evidence(run_id)
    assert [item["outcome"] for item in records] == ["interrupted", "candidate"]
    gateway = machine.gateways[-1]
    assert gateway.ledger.allowance(month_scope("2026-11")).settled == sum(
        item["ledger_nanos"] for item in records
    )


def test_the_loop_command_hands_its_options_to_the_loop(
    store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def record(backend: Any, **options: Any) -> int:
        seen.update(options)
        return 7

    monkeypatch.setattr(worker_main, "work_loop", record)
    argv = ["loop", "--store", str(store.root), "--month-limit-usd", "5"]
    assert worker_main.main([*argv, "--once", "--interval", "3", "--model", "m"]) == 7
    assert seen["month_limit_usd"] == Decimal(5)
    assert (seen["once"], seen["interval"], seen["remote"]) == (True, 3.0, None)
    assert {route.model for route in seen["routes"].values()} == {"m"}


def test_sigterm_in_the_loop_command_exits_130_and_leaves_the_handler_as_it_was(
    store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def terminate(backend: Any, **options: Any) -> int:
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("the signal did not interrupt")

    monkeypatch.setattr(worker_main, "work_loop", terminate)
    before = signal.getsignal(signal.SIGTERM)
    argv = ["loop", "--store", str(store.root), "--month-limit-usd", "5"]
    assert worker_main.main(argv) == 130
    assert signal.getsignal(signal.SIGTERM) == before


def test_a_loop_without_the_provider_key_is_refused_before_the_lock(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY")
    with pytest.raises(RefusedError, match="RELAY_PROVIDER_API_KEY is not set"):
        machine.run()
    assert machine.order == []


def test_the_help_of_loop_gives_the_gateway_its_own_status(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        worker_main.main(["loop", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "Exits 3 when the gateway stops serving" in text
