"""While the month's limit holds the store, nothing that costs a model request starts, and what
costs none goes on."""

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import (
    OWNER,
    backend_of,
    cycles,
    mid_machine,
    mid_submitter,
    month_notices,
    questions,
)
from loop_harness import Machine

from relay_controller.check_result import Executed, Fault, sandbox_failed_line
from relay_controller.checks import LOCAL
from relay_domain.acceptance import CheckOutcome
from relay_domain.control import StoreControl
from relay_domain.money import to_nanos
from relay_domain.states import RunState
from relay_gateway.catalog import load_catalog
from relay_gateway.cost import reservation_nanos
from relay_gateway.fake_provider import FakeUpstream
from relay_store.local import LocalStore
from relay_worker.month_hold import MONTH_ACTOR, held_for_month, least_request
from relay_worker.sdk_worker import DEFAULT_ROUTES

ONE_ATTEMPT = Decimal("0.0215")
SANDBOX = Executed(
    CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("docker went away"), Fault.SANDBOX
)


class FlakyCombined:
    """Runs checks locally, except that the first check of a combined tree finds the sandbox
    gone, which leaves its run verifying."""

    isolated = False

    def __init__(self) -> None:
        self.failed = False
        self.combined = 0

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if tree.name.startswith("relay-combined-"):
            self.combined += 1
            if not self.failed:
                self.failed = True
                log.write_text("")
                return SANDBOX
        return LOCAL.execute(definition, tree, log)


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


@pytest.fixture
def three(tmp_path: Path, store: LocalStore) -> tuple[str, str, str]:
    submit = mid_submitter(tmp_path, store)
    return submit("one"), submit("two"), submit("three")


def control(machine: Machine) -> StoreControl:
    return backend_of(machine).control.store_control()


def test_a_run_that_finished_before_the_limit_is_asked_for_publishing_during_the_hold(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    cycles(machine, 6, month_limit_usd=ONE_ATTEMPT)
    (worked,) = machine.worked()
    assert held_for_month(control(machine)) == "2026-11"
    assert machine.store.run(worked).state is RunState.PUBLISHING
    assert machine.store.publish_request(worked) is not None
    assert [machine.store.attempts(r, "api") for r in three if r != worked] == [(), ()]


def test_a_verifying_runs_combined_check_runs_during_the_hold_and_no_attempt_starts(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    runner = FlakyCombined()
    seen: dict[str, Any] = {}

    def each(number: int) -> None:
        if number == 1:
            (worked,) = machine.worked()
            seen["state"] = machine.store.run(worked).state
            seen["held"] = held_for_month(control(machine))

    cycles(machine, 8, each, month_limit_usd=ONE_ATTEMPT, runner=runner)
    (worked,) = machine.worked()
    assert seen == {"state": RunState.VERIFYING, "held": "2026-11"}
    assert runner.combined >= 2
    assert machine.store.run(worked).state is RunState.PUBLISHING
    assert held_for_month(control(machine)) == "2026-11"
    assert len(month_notices(machine)) == 1
    assert questions(machine, *three) == []


def test_an_owners_pause_on_top_of_the_hold_stops_checks_and_publishing_until_it_is_lifted(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    runner = FlakyCombined()
    seen: dict[str, Any] = {}

    def each(number: int) -> None:
        (worked,) = machine.worked()
        if number == 1:
            backend_of(machine).control.set_store(True, OWNER, machine.clock.now)
        if number == 6:
            seen["state"] = machine.store.run(worked).state
            seen["checks"] = runner.combined
            seen["request"] = machine.store.publish_request(worked)
            backend_of(machine).control.set_store(False, OWNER, machine.clock.now)

    cycles(machine, 14, each, month_limit_usd=ONE_ATTEMPT, runner=runner)
    (worked,) = machine.worked()
    assert (seen["state"], seen["checks"], seen["request"]) == (RunState.VERIFYING, 1, None)
    assert machine.store.run(worked).state is RunState.PUBLISHING
    assert held_for_month(control(machine)) == "2026-11"


def test_with_the_default_routes_and_funds_under_the_cheapest_route_nothing_is_ever_started(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    under = Decimal(least_request(DEFAULT_ROUTES) - 1) / 10**9
    cycles(machine, 6, month_limit_usd=under, routes=DEFAULT_ROUTES)
    held = control(machine)
    assert (held.paused, held.changed_by) == (True, MONTH_ACTOR)
    assert machine.sandbox.calls == []
    assert [machine.store.attempts(run_id, "api") for run_id in three] == [(), (), ()]
    assert machine.fake.requests == []
    assert questions(machine, *three) == []
    assert len(month_notices(machine)) == 1


def test_funds_between_the_cheapest_and_a_dearer_route_start_the_dearer_task_and_close_the_month(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    machine.ask_ceiling = True
    between = Decimal("0.10")
    standard = DEFAULT_ROUTES["standard-code@1"]
    price = load_catalog().price(standard.model)
    assert (
        least_request(DEFAULT_ROUTES)
        < to_nanos(between)
        < reservation_nanos(0, standard.max_output_tokens, price)
    )
    cycles(machine, 6, month_limit_usd=between, routes=DEFAULT_ROUTES)

    (worked,) = machine.worked()
    held = control(machine)
    assert (held.paused, held.changed_by) == (True, MONTH_ACTOR)
    assert len(machine.sandbox.calls) == 1
    assert machine.fake.sent() == []
    assert [item["ledger_nanos"] for item in machine.evidence(worked)] == [0]
    assert len(month_notices(machine)) == 1
    assert [machine.store.attempts(r, "api") for r in three if r != worked] == [(), ()]
