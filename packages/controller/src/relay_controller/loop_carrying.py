"""The loop's carries: which steps start, where they run, and how their results are taken."""

import contextlib
import time
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from relay_controller.busy import RunBusyError
from relay_controller.heartbeat import step_limit
from relay_controller.loop_cycle import Cycle
from relay_controller.loop_steps import Step
from relay_controller.slots import Finished
from relay_domain.running_slots import RunningSlot, SlotWait
from relay_domain.runs import RunRecord
from relay_domain.states import RunState

if TYPE_CHECKING:
    from relay_controller.loop import _Loop

POLL_SECONDS = 1.0
CUT_EVERY = 2.0


def wait_reason(running: int, ahead: int) -> str:
    """What the owner reads of a run waiting for a slot."""
    return f"waiting for a slot: {running} running, {ahead or 'none'} ahead"


class Carrying:
    """Starts a run's attempt in a slot when the budget has room, and takes what it leaves.

    With one slot at most the loop carries each run itself, in its own thread. Every result is
    handled in the loop's thread, so the loop's state is never touched from a slot.
    """

    def __init__(self, loop: "_Loop") -> None:
        self._loop = loop

    def crowded(self, run: RunRecord, now: datetime, done: Cycle) -> bool:
        """Whether the run's step must wait for room beside the steps running; if so, say why."""
        loop = self._loop
        if loop.serial:
            return False
        why = loop.admission.decide(run.run_id, loop.costs.of(run), loop.slots.costs(), now)
        loop.remember_waits()
        if why is None:
            return False
        done.crowded.add(run.run_id)
        done.last = f"waiting for room {run.run_id}: {why}"
        return True

    def waits(self) -> tuple[SlotWait, ...]:
        """The runs whose step is refused a slot, longest waiting first, each with its place."""
        loop = self._loop
        running = len(loop.slots)
        queue = sorted(loop.admission.waiting().items(), key=lambda item: (item[1], item[0]))
        return tuple(
            SlotWait(run_id=run_id, reason=wait_reason(running, ahead), since=since)
            for ahead, (run_id, since) in enumerate(queue)
        )

    def carry(self, run: RunRecord, done: Cycle) -> bool:
        """Start the run's attempt in a slot; the loop takes its result when it ends."""
        loop = self._loop
        before = loop._mark(run.run_id)
        if loop.serial:
            return self._carried(loop._carry_now(run), before, done)
        began = RunningSlot(
            run_id=run.run_id,
            step=Step.CARRY.value,
            started_at=loop.clock(),
            limit_seconds=step_limit(Step.CARRY, lambda: loop.carry_limits.of(run)),
        )
        loop.slots.start(run, loop.costs.of(run), before, lambda: loop._carry_now(run), began)
        return True

    def reap(self, done: Cycle) -> None:
        """Take what the steps that ended left: a run's record, or the error that ended it."""
        for found in self._loop.slots.reap():
            self._ended(found, done)

    def _ended(self, found: Finished, done: Cycle) -> None:
        loop = self._loop
        run = found.run
        done.stale.add(run.run_id)
        try:
            if found.error is not None:
                raise found.error
            if found.record is not None:
                done.progress |= self._carried(found.record, found.before, done)
            loop.damage.cleared(run.run_id)
        except RunBusyError:
            done.last = f"skipped {run.run_id}, held by another controller"
        except Exception as error:
            loop._failed(run, error, False, done)

    def _carried(self, record: RunRecord, before: object, done: Cycle) -> bool:
        loop = self._loop
        loop.state.step_ok(record.run_id)
        moved = loop._mark(record.run_id) != before
        loop.idle.pop(record.run_id, None)
        if not moved and record.state is RunState.RUNNING:
            loop._rest(record, done)
        return moved

    def settle(self, done: Cycle) -> None:
        """After a `once` cycle: wait for the steps started, and give the runs that had to wait for
        room their turn, as often as that takes."""
        while True:
            self.drain(done)
            if not done.crowded:
                return
            again = self._loop.cycle(done.crowded)
            if not again.progress:
                return
            done.crowded = again.crowded

    def drain(self, done: Cycle) -> None:
        """Wait until no step runs, taking what each leaves."""
        loop = self._loop
        loop.beacon.between(loop.cycles, loop.last)
        while True:
            self.reap(done)
            if not len(loop.slots):
                return
            loop.slots.wait(POLL_SECONDS)

    def wait(self, pause: float, sleep: Callable[[float], None]) -> None:
        """Rest for `pause` seconds, or while steps run until one ends or the loop must stop."""
        loop = self._loop
        if not len(loop.slots):
            sleep(pause)
            return
        until = loop.monotonic() + pause
        while not loop.stop() and (left := until - loop.monotonic()) > 0:
            if loop.slots.wait(min(left, POLL_SECONDS)):
                return

    def cut(self, remove: Callable[[], object], seconds: float) -> None:
        """After an interrupt: call `remove` every `CUT_EVERY` seconds until no slot's thread
        runs or `seconds` pass. A failure of `remove`, and a further interrupt, do not end it."""
        slots = self._loop.slots
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if slots.drain(0.0):
                    return
                with contextlib.suppress(Exception):
                    remove()
                if slots.drain(min(CUT_EVERY, max(end - time.monotonic(), 0.0))):
                    return
            except KeyboardInterrupt:
                continue
