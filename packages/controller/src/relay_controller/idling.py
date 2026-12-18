"""The idle exit: a loop with nothing to do for long enough returns, leaving a record of why."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from relay_controller.loop_cycle import Cycle
from relay_controller.parking import parked_runs, wake_after
from relay_domain.lifecycle import Parked
from relay_domain.work import Due

if TYPE_CHECKING:
    from relay_controller.loop import _Loop

IDLE = 10
NOT_RECORDED = 1
START_COST_MARGIN = timedelta(minutes=20)


@dataclass(frozen=True)
class Sleeping:
    """What the loop knows as it stops for want of work. `wake_at` is None when only the owner
    can bring work. `dropped_notices` counts the notices the loop gave up sending."""

    wake_at: datetime | None
    cutover_at: datetime
    parked: tuple[Parked, ...]
    dropped_notices: int = 0


@dataclass(frozen=True)
class IdleExit:
    """When to exit and how: after `after` seconds of idleness on the monotonic clock, and no
    sooner than `min_uptime` seconds after `started`. `flush` runs first and never raises; then
    `record` writes the sleep record and raises when it cannot."""

    after: float
    min_uptime: float
    started: float
    flush: Callable[[], None]
    record: Callable[[Sleeping, datetime], None]


class Idling:
    """Decides after each cycle whether the loop is idle for good.

    The loop is idle when its cycle took no step, `due` says no run has work now and none will
    within `START_COST_MARGIN`, and every notice is settled. After `after` seconds of that, one
    more cycle with a fresh listing makes the final decision.
    """

    def __init__(
        self, config: IdleExit, monotonic: Callable[[], float], say: Callable[[str], None]
    ) -> None:
        self._config = config
        self._monotonic = monotonic
        self._say = say
        self._since: float | None = None
        self._told: set[str] = set()

    def check(self, loop: "_Loop", cycle: "Cycle") -> "tuple[Cycle, Sleeping | None]":
        """The cycle to go on from, and what to leave behind when the loop is to exit."""
        now = self._monotonic()
        if self._quiet(loop, cycle) is None:
            self._since = None
            return cycle, None
        if self._since is None:
            self._since = now
        config = self._config
        if now - self._since < config.after or now - config.started < config.min_uptime:
            return cycle, None
        fresh = loop.cycle()
        due = self._quiet(loop, fresh)
        self._since = None
        if due is None:
            return fresh, None
        parked = parked_runs(loop, fresh, self._tell_once)
        if parked is None:
            return fresh, None
        try:
            wake = wake_after(loop, fresh, due.at)
        except Exception as error:
            self._tell_once(
                "wake", f"loop: when to wake could not be worked out ({type(error).__name__})"
            )
            return fresh, None
        if wake is not None and wake <= loop.clock() + START_COST_MARGIN:
            return fresh, None
        return fresh, Sleeping(wake, loop.state.cutover_at, parked, loop.telling.dropped)

    def leave(self, loop: "_Loop", sleeping: Sleeping) -> int:
        """Flush, mark the heartbeat stopped for idleness, write the sleep record; the exit status."""
        config = self._config
        loop.carrying.drain(Cycle())
        try:
            config.flush()
        except Exception as error:
            self._say(f"loop: flushing before the idle exit failed ({type(error).__name__})")
        loop.beacon.stopped(loop.cycles, loop.last, idle=True)
        try:
            config.record(sleeping, loop.clock())
        except Exception as error:
            self._say(
                f"loop: the sleep record was not written ({type(error).__name__}), "
                f"so the loop exits {NOT_RECORDED} to be started again"
            )
            return NOT_RECORDED
        return IDLE

    def _quiet(self, loop: "_Loop", cycle: "Cycle") -> Due | None:
        if cycle.stale or not cycle.listed or len(loop.slots):
            return None
        try:
            due = loop.due(cycle)
            settled = loop.telling.settled()
        except Exception as error:
            self._tell_once(
                type(error).__name__,
                f"loop: whether it is idle could not be decided ({type(error).__name__})",
            )
            return None
        if due is None or due.now or not settled:
            return None
        if due.at is not None and due.at <= loop.clock() + START_COST_MARGIN:
            return None
        return due

    def _tell_once(self, key: str, line: str) -> None:
        if key not in self._told:
            self._told.add(key)
            self._say(line)
