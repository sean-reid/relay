"""relay-worker loop in process: the start, one gateway for many runs, and the month."""

import time
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from journal_support import leave_killed, sent, settled
from loop_cycles import SMALL_ROUTES
from loop_harness import ANSWERED, RESERVED, Machine, states
from loop_harness import machine as machine
from loop_harness import submit as submit
from loop_harness import two_runs as two_runs

from relay_controller.autopublish import AutoPublisher
from relay_domain.states import AttemptState, RunState
from relay_gateway.admission import month_scope, run_scope
from relay_worker.recovery import RECOVERED_DETAIL


def test_the_start_takes_the_lock_sweeps_recovers_uploads_serves_and_then_loops(
    machine: Machine,
) -> None:
    killed = leave_killed(
        machine.store.scratch, "run-killed", 1, (sent("q1", 500), settled("q1", 120))
    )
    assert machine.run() == 0
    assert machine.order == [
        "_one_invocation",
        "sweep",
        "recover_attempts",
        "upload_missing",
        "serving",
        "run_loop",
    ]
    assert not any("not swept" in line for line in machine.said)
    assert RECOVERED_DETAIL in killed.read_text()


def test_recovery_runs_before_seeding_so_the_gateway_counts_what_the_journal_settled(
    machine: Machine,
) -> None:
    leave_killed(machine.store.scratch, "run-killed", 1, (sent("q1", 500), settled("q1", 120)))
    machine.run()
    (gateway,) = machine.gateways
    assert gateway.ledger.allowance(month_scope("2026-11")).settled == 120
    assert gateway.ledger.allowance(run_scope("run-killed")).settled == 120


def test_two_runs_are_worked_in_turn_through_one_gateway_and_their_spend_adds_up(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    first, second = two_runs
    assert machine.run() == 0
    assert states(machine, first, second) == [RunState.PUBLISHING, RunState.PUBLISHING]
    assert len(machine.gateways) == 1
    (gateway,) = machine.gateways
    spent = {run_id: machine.evidence(run_id)[0]["ledger_nanos"] for run_id in two_runs}
    assert list(spent.values()) == [ANSWERED, ANSWERED]
    assert gateway.ledger.allowance(month_scope("2026-11")).settled == 2 * ANSWERED
    for run_id in two_runs:
        assert gateway.ledger.allowance(run_scope(run_id)).settled == ANSWERED
        assert machine.store.attempts(run_id, "api")[-1].state is AttemptState.ACCEPTED


def test_an_attempt_after_the_clock_enters_the_next_month_is_charged_there(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    machine.after_post = lambda call: machine.clock.jump(timedelta(minutes=20))
    machine.run(month_limit_usd=Decimal("0.03"), routes=SMALL_ROUTES)
    first, second = machine.worked()
    assert machine.evidence(first)[0]["month"] == "2026-11"
    assert machine.evidence(second)[0]["month"] == "2026-12"
    assert [machine.evidence(run_id)[0]["refusal_reason"] for run_id in two_runs] == [None, None]
    (gateway,) = machine.gateways
    assert gateway.ledger.allowance(month_scope("2026-11")).settled == ANSWERED
    assert gateway.ledger.allowance(month_scope("2026-12")).settled == ANSWERED
    assert states(machine, *two_runs) == [RunState.PUBLISHING, RunState.PUBLISHING]


def test_a_spent_month_refuses_the_next_request_in_it(
    machine: Machine, two_runs: tuple[str, str]
) -> None:
    limit = Decimal("0.03")
    assert limit * 10**9 < ANSWERED + RESERVED
    machine.run(month_limit_usd=limit, routes=SMALL_ROUTES)
    first, second = machine.worked()
    refused = machine.evidence(second)[0]
    assert (refused["refusal_reason"], refused["refusal_scope"]) == ("funds", "month:2026-11")
    assert (machine.evidence(first)[0]["ledger_nanos"], refused["ledger_nanos"]) == (ANSWERED, 0)


def test_a_restart_counts_what_the_first_process_spent_once(
    machine: Machine, submit: Callable[..., str]
) -> None:
    limit = Decimal("0.03")
    first = submit("one")
    machine.run(month_limit_usd=limit, routes=SMALL_ROUTES)
    assert machine.evidence(first)[0]["ledger_nanos"] == ANSWERED
    second = submit("two")
    machine.run(month_limit_usd=limit, routes=SMALL_ROUTES)
    gateway = machine.gateways[1]
    assert gateway.ledger.allowance(month_scope("2026-11")).settled == ANSWERED
    refused = machine.evidence(second)[0]
    assert (refused["refusal_reason"], refused["refusal_scope"]) == ("funds", "month:2026-11")


def test_the_publisher_waits_with_the_real_clock_so_a_stop_flag_does_not_shorten_it(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[Callable[[float], None]] = []
    real = AutoPublisher

    def spy(backend: Any, clock: Any, sleep: Callable[[float], None], *rest: Any) -> Any:
        waits.append(sleep)
        return real(backend, clock, sleep, *rest)

    monkeypatch.setattr("relay_worker.loop_main.AutoPublisher", spy)
    assert machine.run(sleep=None) == 0
    (wait,) = waits
    assert wait is time.sleep
