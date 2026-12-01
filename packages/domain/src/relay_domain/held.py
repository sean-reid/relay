"""The time a run was held, for every deadline counted from the store's records: its own pauses and the store's."""

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import NamedTuple

from relay_domain.control import Span, StoreControl
from relay_domain.deadlines import effective_deadline, expired, pause_spans
from relay_domain.events import Event
from relay_domain.questions import Question
from relay_domain.work import MONTH_ACTOR, Month, month_end

__all__ = [
    "MONTH_ACTOR",
    "NOT_HELD",
    "Held",
    "deadline_with",
    "held_for_month",
    "hold_spans_of",
    "holds_every_run",
    "month_hold_began",
    "month_of",
    "passed",
    "stored_month",
]


class Held(NamedTuple):
    """The spans a run is held for, and whether the store's control could not be read.

    A store control that cannot be read holds the run from `now` on, because treating it as
    not paused could start work during a pause the owner asked for.
    """

    spans: tuple[Span, ...]
    damaged: bool = False


NOT_HELD = Held(())


def month_hold_began(control: StoreControl) -> datetime | None:
    """When the store was paused by the month-limit actor, or None when it is not that pause."""
    if control.paused and control.changed_by == MONTH_ACTOR:
        return control.changed_at.astimezone(UTC)
    return None


def held_for_month(control: StoreControl) -> str | None:
    """The month a store control says the loop is holding runs for, or None.

    The hold is set in the month it is for, so the month is the UTC month it began in.
    """
    began = month_hold_began(control)
    return None if began is None else began.strftime("%Y-%m")


def holds_every_run(store: StoreControl | None) -> bool:
    """Whether publishing and every control step wait: the store is paused by anyone but the
    month limit, or its control cannot be read (None). The month limit holds carries alone."""
    return store is None or (store.paused and store.changed_by != MONTH_ACTOR)


def month_of(store: StoreControl | None, now: datetime) -> Month:
    """The month hold the store's control says is in force: a pause the month limit set.

    The hold lasts until the month after `now`, for as long as the pause lasts.
    """
    if store is None or month_hold_began(store) is None:
        return Month()
    return Month(True, month_end(now))


def stored_month(store: StoreControl | None) -> Month:
    """The month hold a reader of the store alone can see: the month the hold began in.

    A hold from an earlier month holds nothing, since a loop that is started releases it.
    """
    began = None if store is None else month_hold_began(store)
    return Month() if began is None else Month(True, month_end(began))


def hold_spans_of(events: Iterable[Event], store: StoreControl | None, now: datetime) -> Held:
    """The run's own pause spans from its events, then the store's spans."""
    own = pause_spans(events)
    if store is None:
        return Held((*own, (now, None)), True)
    return Held((*own, *store.spans))


def deadline_with(
    submitted_at: datetime,
    hours: int,
    questions: Iterable[Question],
    now: datetime,
    held: Held,
) -> datetime:
    """The run's deadline moved by the time it waited on the owner and the time it was held."""
    return effective_deadline(submitted_at, hours, questions, now, held.spans)


def passed(
    submitted_at: datetime,
    hours: int,
    questions: Iterable[Question],
    now: datetime,
    held: Held,
) -> bool:
    """Whether the deadline has passed.

    A run is not held at `now` when no span covers it, and then the deadline is judged at `now`.
    While a span covers `now`, only the time before the earliest such span began counts: the
    deadline is judged at that moment, with the closed spans before it excused. A run past its
    deadline when the hold began is still past it, and one whose deadline would only pass during
    the hold is not.
    """
    asked = tuple(questions)
    begun = [start for start, end in held.spans if start <= now and (end is None or end > now)]
    if not begun:
        return expired(submitted_at, hours, asked, now, held.spans)
    at = min(begun)
    if any(q.asked_at <= at and (q.answered_at is None or q.answered_at > at) for q in asked):
        return False
    before = tuple(span for span in held.spans if span[0] < at)
    return at >= effective_deadline(submitted_at, hours, asked, at, before)
