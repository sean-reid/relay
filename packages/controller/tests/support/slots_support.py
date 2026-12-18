"""Gated attempts and a loop in a thread, for tests that need steps running while others wait."""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

from loop_support import Shop
from slice_support import T0

from relay_controller.admission import Capacity, Cost
from relay_controller.scripted import ScriptedWorker
from relay_controller.workspace import Workspace
from relay_domain.states import AttemptState

GIB = 1 << 30
LIMIT = 120.0
GATE_SECONDS = 600.0
ROOM = Capacity(float("inf"), float("inf"), float("inf"), 2)
LIGHT = Cost(2 * GIB, 1.0, GIB)
BIG = Cost(12 * GIB, 2.0, 4 * GIB)


class Gates:
    """Attempts that stop where a test says: each run's attempt waits for its own release."""

    def __init__(self) -> None:
        self.entered: list[str] = []
        self.threads: dict[str, str] = {}
        self.peak = 0
        self.peak_by_run: dict[str, int] = {}
        self._by_run: dict[str, int] = {}
        self._inside = 0
        self._guard = threading.Lock()
        self.met = 0
        self._out: dict[str, threading.Event] = {}
        self.held: set[str] = set()

    def enter(self, run_id: str) -> None:
        with self._guard:
            self.entered.append(run_id)
            self.threads[run_id] = threading.current_thread().name
            self._inside += 1
            self._by_run[run_id] = self._by_run.get(run_id, 0) + 1
            self.peak_by_run[run_id] = max(self.peak_by_run.get(run_id, 0), self._by_run[run_id])
            self.peak = max(self.peak, self._inside)
            gate = self._out.setdefault(run_id, threading.Event())
            if run_id not in self.held:
                gate.set()
        try:
            assert gate.wait(GATE_SECONDS), f"{run_id} was never released"
        finally:
            with self._guard:
                self._inside -= 1
                self._by_run[run_id] -= 1

    def hold(self, *run_ids: str) -> None:
        with self._guard:
            self.held |= set(run_ids)

    def release(self, *run_ids: str) -> None:
        with self._guard:
            self.held -= set(run_ids)
            for run_id in run_ids:
                self._out.setdefault(run_id, threading.Event()).set()

    def inside(self, run_id: str, seconds: float = LIMIT) -> bool:
        return until(lambda: run_id in self.entered, seconds)


class Gated(ScriptedWorker):
    def __init__(self, workspace: Workspace, shop: Shop, gates: Gates) -> None:
        super().__init__(shop.script, workspace.commit_all)
        self.gates = gates

    def work(self, assignment: Any) -> Any:
        self.gates.enter(assignment.run_id)
        return super().work(assignment)


def until(done: Callable[[], bool], seconds: float = LIMIT) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if done():
            return True
        time.sleep(0.02)
    return done()


def gated(shop: Shop, gates: Gates) -> Callable[[Workspace], Gated]:
    return lambda workspace: Gated(workspace, shop, gates)


def accepted(shop: Shop, run_id: str) -> bool:
    found = shop.records.attempts(run_id, "api")
    return bool(found) and found[-1].state is AttemptState.ACCEPTED


def submit_in_order(shop: Shop, *names: str) -> list[str]:
    return [shop.submit(name, at=T0 + timedelta(seconds=index)) for index, name in enumerate(names)]


@contextmanager
def running(
    shop: Shop, gates: Gates, **options: Any
) -> Iterator[tuple[threading.Event, list[int]]]:
    """The loop in a thread of its own until the block ends; its exit status lands in the list."""
    stopped = threading.Event()
    status: list[int] = []

    def work() -> None:
        status.append(
            shop.loop(stop=stopped.is_set, once=False, make_worker=gated(shop, gates), **options)
        )

    thread = threading.Thread(target=work, name="loop")
    thread.start()
    try:
        yield stopped, status
    finally:
        gates.release(*gates.held, *gates.entered)
        stopped.set()
        thread.join(LIMIT)
        assert not thread.is_alive()
