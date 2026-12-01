"""Sets the store-only view beside the loop's own views, cycle after cycle."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from due_support import Probe

from relay_domain.choice import RunView
from relay_domain.states import RunState
from relay_domain.work import Due, Month, next_work
from relay_store.work_view import StoreViews, store_views


def later(when: datetime | None, now: datetime) -> bool:
    return when is not None and when > now


def loop_local(loop: RunView, store: RunView, now: datetime) -> str | None:
    """The fact only the loop holds that makes it wait where the store-only view sees work."""
    if later(loop.step_not_before, now):
        return "step backoff"
    if later(loop.idle_until, now):
        return "idle until"
    if store.workable and not loop.workable:
        return "unwritten question"
    return None


@dataclass(frozen=True)
class Compared:
    now: datetime
    loop: Due
    store: Due
    explained: tuple[str, ...]


@dataclass
class Agreement:
    """Compares `next_work` over the store-only views with the loop's, each time the probe looks.

    The store-only views are read first, because the loop's viewer writes a missing question.
    """

    probe: Probe
    compared: list[Compared] = field(default_factory=list)
    seen: list[StoreViews] = field(default_factory=list)

    def __call__(self, loop: Any) -> None:
        backend = loop.backend
        now = loop.clock()
        cutover = loop.state.cutover_at
        found = store_views(backend.records, backend.inputs, backend.control, now, backend.scratch)
        views, month, _ = self.probe.views(loop)
        self.seen.append(found)
        loop_due = next_work(views, cutover, now, month)
        store_due = found.due(cutover, now)
        explained: list[str] = []
        if found.complete:
            assert len(found.views) == len(views)
            self._month(loop, found, now)
            for stored, theirs in zip(found.views, views, strict=True):
                explained += self._run(stored.view, theirs, cutover, now, found.month, month)
        else:
            explained.append("damaged run")
        compared = Compared(now, loop_due, store_due, tuple(explained))
        self.compared.append(compared)
        self._check(compared, found.complete)

    @staticmethod
    def _month(loop: Any, found: StoreViews, now: datetime) -> None:
        """The loop's own hook, asked of a run it would carry, says whether the month holds."""
        if loop.before_carry is None:
            return
        for stored in found.views:
            if stored.view.state in (RunState.QUEUED, RunState.RUNNING):
                record = loop.backend.records.run(stored.run_id)
                assert (loop.before_carry(record, now) is not None) == found.month.holding(now)
                return

    @staticmethod
    def _run(
        store: RunView, loop: RunView, cutover: datetime, now: datetime, mine: Month, theirs: Month
    ) -> list[str]:
        """What this one run says on its own: the store-only view may say work where the loop
        waits, and only for a loop-local reason, and never the reverse."""
        ours = next_work([store], cutover, now, mine).now
        the_loops = next_work([loop], cutover, now, theirs).now
        assert ours or not the_loops, (store, loop)
        if ours and not the_loops:
            reason = loop_local(loop, store, now)
            assert reason is not None, (store, loop)
            return [reason]
        return []

    @staticmethod
    def _check(each: Compared, complete: bool) -> None:
        if each.loop.now:
            assert each.store.now, each
            return
        if each.store.now:
            assert each.explained, each
            return
        assert complete
        assert each.store.at is None or each.loop.at is None or each.store.at <= each.loop.at, each
        if each.store.at is None and each.loop.at is not None:
            assert each.loop.why.value == "backoff", each

    def reasons(self) -> set[str]:
        return {reason for each in self.compared for reason in each.explained}
