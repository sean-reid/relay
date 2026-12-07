"""The month's limit holds every run, through the store's own pause, and ends with the month."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import (
    FUNDS_ONE_ATTEMPT,
    FUNDS_ONE_REQUEST_AND_A_HALF,
    OWNER,
    SMALL_ROUTES,
    backend_of,
    cycles,
    mid_machine,
    mid_submitter,
    month_notices,
    questions,
)
from loop_harness import ANSWERED, Machine, ask, states
from scripted import REPORT

from relay_controller.held import deadline_with, hold_spans, read_store
from relay_domain.control import StoreControl
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore
from relay_worker.month_hold import MONTH_ACTOR, held_for_month, month_reason

NOVEMBER = "2026-11"
DECEMBER = "2026-12"
GAVE_UP = {**REPORT, "status": "failed", "summary": "could not do it"}


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


@pytest.fixture
def three(tmp_path: Path, store: LocalStore) -> tuple[str, str, str]:
    submit = mid_submitter(tmp_path, store)
    return submit("one"), submit("two"), submit("three")


def control(machine: Machine) -> StoreControl:
    return backend_of(machine).control.store_control()


def test_the_limit_reached_after_one_attempt_holds_every_run_for_twenty_cycles(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    assert cycles(machine, 20, month_limit_usd=Decimal(FUNDS_ONE_ATTEMPT)) == 0
    assert len(machine.clock.slept) == 20
    (first,) = machine.worked()
    second, third = (run_id for run_id in three if run_id != first)
    assert machine.store.attempts(second, "api") == ()
    assert machine.store.attempts(third, "api") == ()
    held = control(machine)
    assert (held.paused, held.changed_by) == (True, MONTH_ACTOR)
    assert held_for_month(held) == NOVEMBER
    assert questions(machine, *three) == []
    assert states(machine, second, third) == [RunState.QUEUED, RunState.QUEUED]
    assert [n["reason"] for n in month_notices(machine)] == [month_reason(NOVEMBER)]
    assert [line for line in machine.said if "spending limit" in line] == [
        f"loop: {month_reason(NOVEMBER)}"
    ]


def test_a_restart_with_the_same_limit_stays_held_and_says_nothing_more(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    cycles(machine, 3, month_limit_usd=Decimal(FUNDS_ONE_ATTEMPT))
    cycles(machine, 3, month_limit_usd=Decimal(FUNDS_ONE_ATTEMPT))
    assert len(machine.worked()) == 1
    assert held_for_month(control(machine)) == NOVEMBER
    assert len(month_notices(machine)) == 1


def test_a_restart_with_a_larger_limit_resumes_the_store_and_the_waiting_runs(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    cycles(machine, 3, month_limit_usd=Decimal(FUNDS_ONE_ATTEMPT))
    (first,) = machine.worked()
    assert control(machine).paused
    machine.run(month_limit_usd=Decimal("50"), routes=SMALL_ROUTES, once=True)
    assert not control(machine).paused
    assert sorted(machine.worked()[1:]) == sorted(set(three) - {first})
    assert any("the month has room again" in line for line in machine.said)
    assert len(month_notices(machine)) == 1


def test_the_hold_is_not_counted_against_any_runs_deadline(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    cycles(machine, 20, month_limit_usd=Decimal(FUNDS_ONE_ATTEMPT))
    held_at = control(machine).spans[0][0]
    machine.clock.jump(timedelta(days=21))
    machine.run(month_limit_usd=Decimal("50"), routes=SMALL_ROUTES, once=True)
    (start, end) = control(machine).spans[0]
    assert end is not None
    backend = backend_of(machine)
    for run_id in machine.worked()[1:]:
        run = backend.records.run(run_id)
        hours = backend.inputs.manifest(run.input_revision).execution.deadline_hours
        found = hold_spans(backend.records, run_id, read_store(backend.control), machine.clock.now)
        moved = deadline_with(run.submitted_at, hours, (), machine.clock.now, found)
        assert moved == run.submitted_at + timedelta(hours=hours) + (end - start)
    assert start == held_at
    assert end - start > timedelta(days=20)


def test_the_next_month_resumes_the_store_and_nothing_is_asked_of_the_owner(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    def next_month(number: int) -> None:
        if number == 5:
            machine.clock.jump(timedelta(days=21))

    cycles(machine, 12, next_month, month_limit_usd=Decimal(FUNDS_ONE_ATTEMPT))
    first, second = machine.worked()
    (third,) = set(three) - {first, second}
    assert machine.evidence(second)[0]["month"] == DECEMBER
    assert questions(machine, *three) == []
    assert machine.store.attempts(second, "api")[0].state is AttemptState.ACCEPTED
    assert [n["reason"] for n in month_notices(machine)] == [
        month_reason(NOVEMBER),
        month_reason(DECEMBER),
    ]
    assert held_for_month(control(machine)) == DECEMBER
    assert machine.store.attempts(third, "api") == ()


def test_an_owners_pause_is_never_lifted_by_the_loop(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    backend = backend_of(machine)
    backend.control.set_store(True, OWNER, machine.clock.now)

    def next_month(number: int) -> None:
        if number == 3:
            machine.clock.jump(timedelta(days=21))

    cycles(machine, 6, next_month, month_limit_usd=Decimal(FUNDS_ONE_ATTEMPT))
    paused = control(machine)
    assert (paused.paused, paused.changed_by) == (True, OWNER)
    assert machine.worked() == []
    assert month_notices(machine) == []


def test_an_owner_resuming_by_hand_while_the_limit_is_reached_is_held_again_with_no_second_notice(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    def resumes(number: int) -> None:
        if number == 5:
            backend_of(machine).control.set_store(False, OWNER, machine.clock.now)

    cycles(machine, 12, resumes, month_limit_usd=Decimal(FUNDS_ONE_ATTEMPT))
    held = control(machine)
    assert (held.paused, held.changed_by) == (True, MONTH_ACTOR)
    assert len(held.spans) == 2
    assert len(machine.worked()) == 1
    assert len(month_notices(machine)) == 1
    assert len([line for line in machine.said if "spending limit" in line]) == 2


def test_an_attempt_in_flight_at_the_limit_ends_without_a_question_and_without_using_an_ask(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    def asks_again(call: dict[str, Any]) -> None:
        base = f"http://127.0.0.1:{call['gateway_port']}"
        ask(base, call["env"]["RELAY_ATTEMPT_TOKEN"])

    machine.after_post = asks_again
    machine.report = GAVE_UP
    cycles(machine, 4, month_limit_usd=Decimal(FUNDS_ONE_REQUEST_AND_A_HALF))
    (first,) = machine.worked()
    others = set(three) - {first}
    (attempt,) = machine.store.attempts(first, "api")
    assert attempt.state is AttemptState.CANCELLED
    assert attempt.failure_category is FailureCategory.INFRASTRUCTURE
    (item,) = machine.evidence(first)
    assert item["outcome"] == "month_closed"
    assert item["ledger_nanos"] == ANSWERED
    assert (item["refusal_reason"], item["refusal_scope"]) == ("funds", f"month:{NOVEMBER}")
    (task,) = machine.store.tasks(first)
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)
    assert questions(machine, *three) == []
    assert [machine.store.attempts(run_id, "api") for run_id in others] == [(), ()]
    assert held_for_month(control(machine)) == NOVEMBER
    assert [n["reason"] for n in month_notices(machine)] == [month_reason(NOVEMBER)]


def test_a_candidate_handed_in_before_the_limit_refused_a_request_is_accepted_and_the_month_is_held(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    def asks_again(call: dict[str, Any]) -> None:
        base = f"http://127.0.0.1:{call['gateway_port']}"
        ask(base, call["env"]["RELAY_ATTEMPT_TOKEN"])

    machine.after_post = asks_again
    cycles(machine, 4, month_limit_usd=Decimal(FUNDS_ONE_REQUEST_AND_A_HALF))
    (first,) = machine.worked()
    others = set(three) - {first}
    (attempt,) = machine.store.attempts(first, "api")
    assert attempt.state is AttemptState.ACCEPTED
    (item,) = machine.evidence(first)
    assert item["outcome"] == "candidate"
    assert item["ledger_nanos"] == ANSWERED
    assert (item["refusal_reason"], item["refusal_scope"]) == ("funds", f"month:{NOVEMBER}")
    (task,) = machine.store.tasks(first)
    assert (task.state, task.infrastructure_retries) == (TaskState.ACCEPTED, 0)
    assert [machine.store.attempts(run_id, "api") for run_id in others] == [(), ()]
    assert questions(machine, *three) == []
    assert held_for_month(control(machine)) == NOVEMBER
    assert [n["reason"] for n in month_notices(machine)] == [month_reason(NOVEMBER)]


def test_the_retry_after_the_hold_is_an_ordinary_attempt_and_spend_is_counted_once(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    asked: list[str] = []

    def asks_once(call: dict[str, Any]) -> None:
        machine.report = dict(REPORT)
        if not asked:
            asked.append(call["log"].parts[call["log"].parts.index("runs") + 1])
            ask(f"http://127.0.0.1:{call['gateway_port']}", call["env"]["RELAY_ATTEMPT_TOKEN"])
            machine.report = GAVE_UP

    def next_month(number: int) -> None:
        if number == 4:
            machine.clock.jump(timedelta(days=21))

    machine.after_post = asks_once
    cycles(machine, 8, next_month, month_limit_usd=Decimal(FUNDS_ONE_REQUEST_AND_A_HALF))
    (first,) = asked
    attempts = machine.store.attempts(first, "api")
    assert [a.state for a in attempts] == [AttemptState.CANCELLED, AttemptState.ACCEPTED]
    assert [item["month"] for item in machine.evidence(first)] == [NOVEMBER, DECEMBER]
    assert [item["ledger_nanos"] for item in machine.evidence(first)] == [ANSWERED, ANSWERED]
    assert questions(machine, *three) == []


def test_a_task_scope_refusal_fails_the_task_and_asks_nobody(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    run_id = mid_submitter(tmp_path, store)("small", "0.015")
    machine.run(month_limit_usd=Decimal("50"), routes=SMALL_ROUTES, once=True)
    (item,) = machine.evidence(run_id)
    assert (item["outcome"], item["refusal_scope"]) == ("out_of_funds", f"task:{run_id}/api")
    assert states(machine, run_id) == [RunState.FAILED]
    assert questions(machine, run_id) == []
    assert not control(machine).paused
    assert month_notices(machine) == []
