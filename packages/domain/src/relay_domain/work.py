"""Whether any run has work now, and if not when the first will: one answer for every caller.

The controller loop asks it with its full view of each run. A starter that reads only the store
asks it with views built by `RunView.from_store`, which take every loop-local fact as absent.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from relay_domain.choice import Choice, RunView, Step, choose
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState, is_terminal

__all__ = ["MONTH_ACTOR", "NOT_HELD", "Due", "Month", "Why", "month_end", "next_work"]

MONTH_ACTOR = Actor(kind=ActorKind.CONTROLLER, id="month-limit")
EXPIRING = (RunState.QUEUED, RunState.RUNNING)


class Why(StrEnum):
    WORK = "work"
    BACKOFF = "backoff"
    RETRY = "retry"
    REST = "rest"
    DEADLINE = "deadline"
    MONTH = "month"
    HELD = "held"
    OWNER = "owner"
    NONE = "none"


@dataclass(frozen=True)
class Due:
    """Some run has a step to take now, or else the earliest time one may, or None when only the
    owner can bring work. `why` names what the answer waits for."""

    now: bool
    at: datetime | None
    why: Why


@dataclass(frozen=True)
class Month:
    """Whether the store is held for the month's spending limit, and until when.

    A hold with no end waits for the owner. A hold whose end has passed is not a hold.
    """

    held: bool = False
    until: datetime | None = None

    def holding(self, now: datetime) -> bool:
        return self.held and (self.until is None or self.until > now)


NOT_HELD = Month()

type Wake = tuple[datetime, Why]


def month_end(when: datetime) -> datetime:
    """The start of the UTC month after the one `when` falls in."""
    when = when.astimezone(UTC)
    year, month = (when.year + 1, 1) if when.month == 12 else (when.year, when.month + 1)
    return datetime(year, month, 1, tzinfo=UTC)


def _carry_held(run: RunView, month: Month, now: datetime) -> tuple[bool, list[Wake]]:
    """Whether a carry is kept back now, and the times it may come free.

    A hook's hold keeps it back until the hook's time. The month holds every carry but a
    verifying run's, and never one that would stop the run for its deadline; a queued or running
    run is looked at again at its deadline when that comes before the month ends.
    """
    held = False
    wakes: list[Wake] = []
    if run.carry_held_until is not None and run.carry_held_until > now:
        held = True
        wakes.append((run.carry_held_until, Why.HELD))
    if month.holding(now) and run.state is not RunState.VERIFYING and not run.stop_due:
        held = True
        if month.until is not None:
            wakes.append((month.until, Why.MONTH))
        if (
            run.state in EXPIRING
            and run.deadline is not None
            and now < run.deadline
            and (month.until is None or run.deadline < month.until)
        ):
            wakes.append((run.deadline, Why.DEADLINE))
    return held, wakes


def _waited(run: RunView, choice: Choice) -> Wake | None:
    if choice.wake is None:
        return None
    if run.control_pending or choice.wake == run.step_not_before:
        return choice.wake, Why.BACKOFF
    if run.state is RunState.PUBLISHING:
        return choice.wake, Why.RETRY
    return choice.wake, Why.REST


def next_work(runs: Iterable[RunView], cutover: datetime, now: datetime, month: Month) -> Due:
    """Whether any run has a step to take at `now`, and if not when the first may.

    A run has work when `choose` gives it anything but a wait, except a carry that a hook's hold
    or the month's hold keeps back. Otherwise the answer is the earliest time a run's wait ends,
    a hold ends, or a deadline falls; with none, only the owner can bring work.
    """
    wakes: list[Wake] = []
    waiting = False
    for run in runs:
        choice = choose(run, cutover, now)
        if choice.step is Step.CARRY:
            held, held_wakes = _carry_held(run, month, now)
            if not held:
                return Due(True, None, Why.WORK)
            waiting = True
            wakes.extend(held_wakes)
        elif choice.step is Step.WAIT:
            waiting = waiting or not is_terminal(run.state)
            found = _waited(run, choice)
            if found is not None:
                wakes.append(found)
        else:
            return Due(True, None, Why.WORK)
    if wakes:
        at, why = min(wakes, key=lambda wake: wake[0])
        return Due(False, at, why)
    return Due(False, None, Why.OWNER if waiting else Why.NONE)
