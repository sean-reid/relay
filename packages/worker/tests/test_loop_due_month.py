"""`next_work` against the real month hold: it says work exactly when the loop's next cycle takes a
step, through the hold and the turn of the month."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from due_support import Probe, agree
from loop_cycles import MIDMONTH, OWNER, backend_of, cycles, mid_machine, mid_submitter
from loop_harness import Machine

from relay_controller.check_result import Executed, Fault, sandbox_failed_line
from relay_controller.checks import LOCAL
from relay_controller.held import held_for_month
from relay_domain.acceptance import CheckOutcome
from relay_domain.control import Wanted
from relay_domain.states import RunState
from relay_domain.work import Due, Why, month_end
from relay_gateway.fake_provider import FakeUpstream
from relay_store.local import LocalStore
from relay_store.work_view import store_views

ONE_ATTEMPT = Decimal("0.0215")
TURN = "2026-12"


class FlakyCombined:
    """Runs checks locally, except that the first check of a combined tree fails to start the
    sandbox, which leaves its run verifying."""

    isolated = False

    def __init__(self) -> None:
        self.failed = False

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if tree.name.startswith("relay-combined-") and not self.failed:
            self.failed = True
            log.write_text("")
            return Executed(
                CheckOutcome.ENVIRONMENT_ERROR,
                None,
                sandbox_failed_line("docker went away"),
                Fault.SANDBOX,
            )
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


def month_of_hold(machine: Machine) -> str | None:
    return held_for_month(backend_of(machine).control.store_control())


def test_queued_runs_wait_for_the_month_and_the_release_at_its_turn_is_work(
    machine: Machine, three: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = Probe()
    probe.install(monkeypatch)
    probe.actions.append(
        (
            lambda: month_of_hold(machine) is not None and len(probe.log) >= 6,
            lambda: machine.clock.jump(timedelta(days=21)),
        )
    )
    cycles(machine, 14, month_limit_usd=ONE_ATTEMPT)
    agree(probe.log)
    assert "work" in probe.reasons()
    assert any(not cycle.steps for cycle in probe.log)
    assert len(machine.worked()) >= 2
    assert sum(machine.store.run(run).state is not RunState.QUEUED for run in three) >= 2
    assert month_of_hold(machine) in {"2026-11", TURN}


def test_a_verifying_runs_check_and_a_publishing_run_proceed_during_the_hold(
    machine: Machine, three: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = Probe()
    probe.install(monkeypatch)
    cycles(machine, 10, month_limit_usd=ONE_ATTEMPT, runner=FlakyCombined())
    agree(probe.log)
    (worked,) = machine.worked()
    assert machine.store.run(worked).state is RunState.PUBLISHING
    assert any(cycle.steps and cycle.before and cycle.before.now for cycle in probe.log[1:])
    assert "work" in probe.reasons()


def test_a_hold_from_an_earlier_month_is_work_for_a_reader_of_the_store_alone(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    cycles(machine, 12, month_limit_usd=ONE_ATTEMPT)
    assert month_of_hold(machine) == "2026-11"
    backend = backend_of(machine)
    (stuck,) = machine.worked()
    backend.control.request(stuck, Wanted.CANCELLED, OWNER, machine.clock.now)
    cycles(machine, 3, month_limit_usd=ONE_ATTEMPT)
    assert machine.store.run(stuck).state is RunState.CANCELLED
    worked = len(machine.worked())
    queued = [run for run in three if machine.store.run(run).state is RunState.QUEUED]
    assert queued

    def view() -> Due:
        now = machine.clock.now
        found = store_views(backend.records, backend.inputs, backend.control, now)
        return found.due(MIDMONTH, now)

    assert view() == Due(False, month_end(machine.clock.now), Why.MONTH)
    machine.clock.jump(timedelta(days=21))
    assert backend.control.store_control().paused
    assert view().now
    cycles(machine, 4, month_limit_usd=ONE_ATTEMPT)
    assert len(machine.worked()) > worked
    assert month_of_hold(machine) in {None, TURN}
