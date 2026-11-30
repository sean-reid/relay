"""The sweep of orphaned containers and networks between cycles."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import cycles, mid_machine, mid_submitter
from loop_harness import Machine

from relay_controller.checks import LOCAL
from relay_controller.dockerio import SandboxError
from relay_controller.orphans import Swept
from relay_domain.states import RunState
from relay_store.local import LocalStore
from relay_worker import loop_main
from relay_worker.loop_sweep import SWEEP_EVERY, PeriodicSweep
from relay_worker.loop_worker import LoopWorker

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


class Remover:
    def __init__(self, *results: Swept | Exception) -> None:
        self.results = list(results)
        self.calls = 0

    def __call__(self) -> Swept:
        self.calls += 1
        found = self.results.pop(0) if self.results else Swept(0, 0, 0)
        if isinstance(found, Exception):
            raise found
        return found


def test_the_sweep_runs_once_every_ten_minutes_of_the_clock() -> None:
    remover, said = Remover(Swept(2, 1, 0)), list[str]()
    sweeper = PeriodicSweep(remover, lambda: True, said.append, T0)
    for seconds in (0, 60, 599):
        sweeper(T0 + timedelta(seconds=seconds))
    assert remover.calls == 0
    sweeper(T0 + SWEEP_EVERY)
    sweeper(T0 + SWEEP_EVERY + timedelta(seconds=599))
    assert remover.calls == 1
    sweeper(T0 + 2 * SWEEP_EVERY)
    assert remover.calls == 2
    assert said == ["swept 2 containers and 1 networks left behind while the loop ran"]


def test_a_docker_error_skips_that_sweep_quietly_and_the_next_one_is_ten_minutes_on() -> None:
    remover, said = Remover(SandboxError("docker ps failed")), list[str]()
    sweeper = PeriodicSweep(remover, lambda: True, said.append, T0)
    sweeper(T0 + SWEEP_EVERY)
    sweeper(T0 + SWEEP_EVERY + timedelta(minutes=1))
    assert (remover.calls, said) == (1, [])


def test_nothing_is_swept_before_the_sweep_at_the_start_has_been_done() -> None:
    remover, ready = Remover(), [False]
    sweeper = PeriodicSweep(remover, lambda: ready[0], lambda line: None, T0)
    sweeper(T0 + SWEEP_EVERY)
    assert remover.calls == 0
    ready[0] = True
    sweeper(T0 + SWEEP_EVERY)
    assert remover.calls == 1


class Windows:
    """Whether an attempt or a check of this process is in progress, as the sweep sees it."""

    def __init__(self) -> None:
        self.attempt = False
        self.check = False
        self.sweeps: list[tuple[bool, bool, bool, datetime]] = []


class WatchedRunner:
    def __init__(self, windows: Windows) -> None:
        self.isolated = LOCAL.isolated
        self._windows = windows

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        self._windows.check = True
        try:
            return LOCAL.execute(definition, tree, log)
        finally:
            self._windows.check = False


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


@pytest.fixture
def windows(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> Windows:
    seen = Windows()
    work = LoopWorker.work

    def watched_work(self: LoopWorker, assignment: Any) -> Any:
        seen.attempt = True
        try:
            return work(self, assignment)
        finally:
            seen.attempt = False

    def sweep(store: str, instance: str, *, all_states: bool) -> Swept:
        seen.sweeps.append((all_states, seen.attempt, seen.check, machine.clock.now))
        return Swept(1, 0, 0)

    monkeypatch.setattr(LoopWorker, "work", watched_work)
    monkeypatch.setattr(loop_main, "sweep", sweep)
    return seen


def test_a_sweep_never_runs_while_an_attempt_or_a_check_is_in_progress(
    machine: Machine, windows: Windows, tmp_path: Path, store: LocalStore
) -> None:
    submit = mid_submitter(tmp_path, store)
    runs = [submit(name) for name in ("one", "two", "three")]
    machine.after_post = lambda call: machine.clock.jump(SWEEP_EVERY + timedelta(minutes=1))
    cycles(machine, 2, runner=WatchedRunner(windows), month_limit_usd=Decimal("50"))
    periodic = [found for found in windows.sweeps if not found[0]]
    assert len(periodic) >= 2
    assert all(not attempt and not check for _, attempt, check, _ in windows.sweeps)
    assert len(machine.worked()) == 3
    assert [machine.store.run(run_id).state for run_id in runs] == [RunState.PUBLISHING] * 3
    assert any("swept 1 containers and 0 networks left behind" in line for line in machine.said)


def test_the_start_sweeps_every_state_and_the_loop_then_sweeps_at_most_every_ten_minutes(
    machine: Machine, windows: Windows
) -> None:
    cycles(machine, 25, month_limit_usd=Decimal("50"))
    start, *periodic = windows.sweeps
    assert start[0] is True
    assert [found[0] for found in periodic] == [False] * len(periodic)
    times = [found[3] for found in periodic]
    assert len(times) >= 2
    assert all(later - earlier >= SWEEP_EVERY for earlier, later in pairwise(times))


def test_a_docker_error_in_a_periodic_sweep_does_not_stop_the_loop(
    machine: Machine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, store: LocalStore
) -> None:
    calls: list[bool] = []

    def sweep(store: str, instance: str, *, all_states: bool) -> Swept:
        calls.append(all_states)
        if not all_states:
            raise SandboxError("docker ps failed")
        return Swept(0, 0, 0)

    monkeypatch.setattr(loop_main, "sweep", sweep)
    run_id = mid_submitter(tmp_path, store)("one")
    machine.after_post = lambda call: machine.clock.jump(SWEEP_EVERY + timedelta(minutes=1))
    assert cycles(machine, 2, month_limit_usd=Decimal("50")) == 0
    assert False in calls
    assert machine.store.run(run_id).state is RunState.PUBLISHING
    assert not any("docker ps failed" in line for line in machine.said)
