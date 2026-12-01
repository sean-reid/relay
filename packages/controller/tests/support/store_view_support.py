"""Sets the store-only view beside the loop's own views, cycle after cycle."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from due_support import Probe

from relay_domain.choice import RunView, Step, choose
from relay_domain.work import Due, next_work
from relay_store.work_view import StoreViews, store_views


def later(when: datetime | None, now: datetime) -> bool:
    return when is not None and when > now


def loop_local(loop: RunView, store: RunView, now: datetime) -> str | None:
    """The fact only the loop holds that makes it wait where the store-only view sees work."""
    if later(loop.step_not_before, now):
        return "step backoff"
    if loop.control_pending and later(loop.control_not_before, now):
        return "control backoff"
    if later(loop.idle_until, now):
        return "idle until"
    if not loop.held_here:
        return "workspace elsewhere"
    if later(loop.publish_not_before, now) and loop.publish_not_before != store.publish_not_before:
        return "publish backoff"
    return None


@dataclass(frozen=True)
class Compared:
    now: datetime
    loop: Due
    store: Due
    explained: tuple[str, ...]


@dataclass
class Agreement:
    """Compares `next_work` over the store-only views with the loop's, each time the probe looks."""

    probe: Probe
    compared: list[Compared] = field(default_factory=list)
    seen: list[StoreViews] = field(default_factory=list)

    def __call__(self, loop: Any) -> None:
        backend = loop.backend
        views, month, now = self.probe.views(loop)
        cutover = loop.state.cutover_at
        loop_due = next_work(views, cutover, now, month)
        found = store_views(backend.records, backend.inputs, backend.control, now, backend.scratch)
        self.seen.append(found)
        store_due = next_work(found.runs(), cutover, now, found.month)
        explained: list[str] = []
        if found.complete:
            assert len(found.views) == len(views)
            for mine, theirs in zip(found.runs(), views, strict=True):
                explained += self._run(mine, theirs, cutover, now)
        else:
            store_due = Due(True, None, store_due.why)
            explained.append("damaged run")
        self.compared.append(Compared(now, loop_due, store_due, tuple(explained)))
        self._check(self.compared[-1])

    @staticmethod
    def _run(store: RunView, loop: RunView, cutover: datetime, now: datetime) -> list[str]:
        theirs = choose(loop, cutover, now).step
        mine = choose(store, cutover, now).step
        if theirs is not Step.WAIT:
            assert mine is theirs, (store, loop)
            return []
        if mine is Step.WAIT:
            return []
        reason = loop_local(loop, store, now)
        assert reason is not None, (store, loop)
        return [reason]

    @staticmethod
    def _check(each: Compared) -> None:
        if each.loop.now:
            assert each.store.now, each
            return
        if each.store.now:
            assert each.explained, each
            return
        assert each.store.at is None or each.loop.at is None or each.store.at <= each.loop.at, each
        if each.store.at is None and each.loop.at is not None:
            assert each.loop.why.value == "backoff", each

    def reasons(self) -> set[str]:
        return {reason for each in self.compared for reason in each.explained}
