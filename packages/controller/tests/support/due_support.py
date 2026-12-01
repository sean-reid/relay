"""Watches a real loop: what `next_work` says before each cycle and after it, and the steps the cycle took."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest
from loop_support import Shop

import relay_controller.loop as loop_module
from relay_controller.loop_due import month_of, with_deadline
from relay_domain.work import Due, next_work

STEP_WORDS = ("control", "carry", "request", "publish")
Action = tuple[Callable[[], bool], Callable[[], object]]


@dataclass
class Cycle:
    """One cycle: when it began and ended, the steps it took, and what `next_work` said."""

    began: datetime
    ended: datetime
    before: Due | None
    after: Due | None
    steps: list[str]
    acted: bool


@dataclass
class Probe:
    """Wraps the loop's cycle. `before` is `next_work` over a fresh read of the store taken as
    the cycle begins; `after` is what the loop's own `due` says as the cycle ends."""

    shop: Shop
    actions: list[Action] = field(default_factory=list)
    log: list[Cycle] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)

    def install(self, patched: pytest.MonkeyPatch) -> None:
        real = loop_module._Loop.cycle
        probe = self

        def cycle(loop: Any) -> Any:
            acted = probe._act()
            began, before = loop.clock(), probe._fresh(loop)
            mark = len(probe.lines)
            done = real(loop)
            steps = [line for line in probe.lines[mark:] if line.split(" ")[1] in STEP_WORDS]
            probe.log.append(Cycle(began, loop.clock(), before, loop.due(done), steps, acted))
            return done

        patched.setattr(loop_module._Loop, "cycle", cycle)

    def _act(self) -> bool:
        for index, (ready, act) in enumerate(self.actions):
            if ready():
                act()
                del self.actions[index]
                return True
        return False

    def _fresh(self, loop: Any) -> Due | None:
        """`next_work` over views read afresh for every live run, as the cycle will see them."""
        now = loop.clock()
        runs = loop._live(loop_module._Cycle())
        month = month_of(loop.owner.store)
        views = []
        for run in runs:
            record = loop.backend.records.run(run.run_id)
            view = loop.owner.view(
                loop.viewer.view(record, now, loop._idle_until(run.run_id, now)), record
            )
            if month.holding(now):
                view = with_deadline(loop.backend, record, view, now, loop.owner.store)
            views.append(view)
        return next_work(views, loop.state.cutover_at, now, month)

    def run(self, cycles: int, **options: Any) -> list[Cycle]:
        """Run the loop until `cycles` cycles are done, sleeping between them as it does."""
        self.shop.loop(
            once=False,
            stop=lambda: len(self.log) >= cycles,
            say=self.lines.append,
            **options,
        )
        return self.log

    def reasons(self) -> set[str]:
        said = [due for cycle in self.log for due in (cycle.before, cycle.after)]
        return {due.why.value for due in said if due is not None}


def agree(log: list[Cycle]) -> None:
    """The loop's cycle takes a step exactly when `next_work` said it would, and the loop sleeps
    no longer than the time `next_work` named."""
    assert log
    for index, cycle in enumerate(log):
        assert cycle.before is not None
        assert bool(cycle.steps) == cycle.before.now, (index, cycle.before, cycle.steps)
        assert cycle.after is not None
        if index == 0 or cycle.acted:
            continue
        last = log[index - 1]
        assert last.after is not None
        if last.after.now:
            assert cycle.steps, (index, last.after)
            continue
        if last.after.at is not None:
            assert cycle.began <= last.after.at, (index, last.after)
            if cycle.began < last.after.at:
                assert not cycle.steps, (index, last.after, cycle.steps)
        else:
            assert not cycle.steps, (index, last.after, cycle.steps)
