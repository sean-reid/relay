"""Watches a real loop: what `next_work` says before each cycle and after it, and the steps the cycle took."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

import pytest

import relay_controller.loop as loop_module
from relay_controller.loop_due import month_of, with_stop_due
from relay_controller.loop_listing import list_runs
from relay_domain.states import is_terminal
from relay_domain.work import NOT_HELD, Due, next_work
from relay_store.records import sort_key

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
    """Wraps the loop's cycle. `before` is `next_work` over views read afresh as the cycle
    begins; `after` is what the loop's own `due` says as the cycle ends. An action fires at the
    start of the first cycle after its condition holds."""

    actions: list[Action] = field(default_factory=list)
    log: list[Cycle] = field(default_factory=list)
    taken: list[str] = field(default_factory=list)

    def install(self, patched: pytest.MonkeyPatch) -> None:
        real_cycle = loop_module._Loop.cycle
        real_step = loop_module._Loop._step
        probe = self

        def step(loop: Any, step: Any, run: Any, done: Any) -> Any:
            probe.taken.append(f"{step.value} {run.run_id}")
            return real_step(loop, step, run, done)

        def cycle(loop: Any) -> Any:
            acted = probe._act()
            began = loop.clock()
            try:
                before = probe._fresh(loop)
            except Exception:
                before = None
            probe.taken.clear()
            done = real_cycle(loop)
            probe.log.append(
                Cycle(began, loop.clock(), before, loop.due(done), list(probe.taken), acted)
            )
            return done

        patched.setattr(loop_module._Loop, "_step", step)
        patched.setattr(loop_module._Loop, "cycle", cycle)

    def _act(self) -> bool:
        for index, (ready, act) in enumerate(self.actions):
            if ready():
                act()
                del self.actions[index]
                return True
        return False

    def _fresh(self, loop: Any) -> Due | None:
        """`next_work` over views read afresh for every live run, as the cycle will see them.

        It lists the runs and reads the views the way `_visit` does, and re-reads the store's
        control; it does not repeat the cycle's own bookkeeping. Viewing a question that needs
        input heals it, which the cycle's own visit does again with the same result.
        """
        now = loop.clock()
        listed, _ = list_runs(loop.backend)
        loop.owner.holding()
        month = month_of(loop.owner.store, now) if loop.before_carry is not None else NOT_HELD
        views = []
        for run in sorted((r for r in listed if not is_terminal(r.state)), key=sort_key):
            record = loop.backend.records.run(run.run_id)
            view = loop.viewer.view(record, now, loop._idle_until(run.run_id, now))
            view = replace(loop.owner.view(view, record), store_paused=loop.owner.paused)
            if month.holding(now):
                view = with_stop_due(loop.backend, record, view, now, loop.owner.store)
            views.append(view)
        return next_work(views, loop.state.cutover_at, now, month)

    def reasons(self) -> set[str]:
        said = [due for cycle in self.log for due in (cycle.before, cycle.after)]
        return {due.why.value for due in said if due is not None}


@dataclass
class ShopProbe(Probe):
    """A probe over the controller tests' file store."""

    shop: Any = None

    def run(self, cycles: int, **options: Any) -> list[Cycle]:
        """Run the loop until `cycles` cycles are done, sleeping between them as it does."""
        self.shop.loop(once=False, stop=lambda: len(self.log) >= cycles, **options)
        return self.log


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
