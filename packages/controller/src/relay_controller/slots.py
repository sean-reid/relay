"""Threads that carry runs, so the loop's own thread never waits on an attempt.

A slot carries one run's step. The loop thread starts it, and takes what it left behind with
`reap`: the run's record or the error it raised. The loop thread alone handles the result, so its
own state (backoffs, notices, idle marks) is never touched from a slot's thread.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass

from relay_controller.admission import Cost
from relay_domain.runs import RunRecord

__all__ = ["Finished", "Slots"]


@dataclass(frozen=True)
class Finished:
    """A slot's end: the run's record, or the error that ended it. `run` and `before` are the
    record and what the loop noted of the run when the step began."""

    run: RunRecord
    before: object
    record: RunRecord | None
    error: BaseException | None


class Slots:
    def __init__(self) -> None:
        self._guard = threading.Condition()
        self._running: dict[str, Cost] = {}
        self._done: list[Finished] = []

    def __contains__(self, run_id: object) -> bool:
        with self._guard:
            return run_id in self._running

    def __len__(self) -> int:
        with self._guard:
            return len(self._running)

    def costs(self) -> dict[str, Cost]:
        """What each running step weighs, by run."""
        with self._guard:
            return dict(self._running)

    def start(
        self, run: RunRecord, cost: Cost, before: object, work: Callable[[], RunRecord]
    ) -> None:
        """Run `work` on a thread of its own as the step of `run`, which has none running."""
        run_id = run.run_id

        def target() -> None:
            record: RunRecord | None = None
            error: BaseException | None = None
            try:
                record = work()
            except BaseException as caught:
                error = caught
            with self._guard:
                self._running.pop(run_id, None)
                self._done.append(Finished(run, before, record, error))
                self._guard.notify_all()

        thread = threading.Thread(target=target, name=f"slot-{run_id}", daemon=True)
        with self._guard:
            if run_id in self._running:
                raise RuntimeError(f"run {run_id} already has a step running")
            self._running[run_id] = cost
        thread.start()

    def reap(self) -> list[Finished]:
        """The steps that ended since the last call, oldest first."""
        with self._guard:
            done, self._done = self._done, []
        return done

    def wait(self, seconds: float) -> bool:
        """Wait until a step has ended that `reap` has not returned, or `seconds` pass, or
        nothing runs; whether a step is waiting to be reaped."""
        with self._guard:
            if not self._done and self._running:
                self._guard.wait(seconds)
            return bool(self._done)

    def drain(self, seconds: float | None = None) -> bool:
        """Wait until nothing runs, or `seconds` pass; whether nothing runs."""
        with self._guard:
            self._guard.wait_for(lambda: not self._running, seconds)
            return not self._running
