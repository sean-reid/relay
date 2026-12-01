"""The time a run was held, for every deadline the controller counts: its own pauses and the store's."""

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import NamedTuple

from relay_domain.control import NEVER_PAUSED, Span, StoreControl
from relay_domain.deadlines import effective_deadline, expired, pause_spans
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import Question
from relay_store.control import ControlRecords
from relay_store.errors import DamagedControlError
from relay_store.records import Records

__all__ = [
    "MONTH_ACTOR",
    "NOT_HELD",
    "Held",
    "deadline_with",
    "held_for_month",
    "hold_spans",
    "month_hold_began",
    "passed",
    "read_store",
]


MONTH_ACTOR = Actor(kind=ActorKind.CONTROLLER, id="month-limit")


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


def read_store(control: ControlRecords | None) -> StoreControl | None:
    """The store's control, or None when it is damaged. No control records means never paused."""
    if control is None:
        return NEVER_PAUSED
    try:
        return control.store_control()
    except DamagedControlError:
        return None


def hold_spans(records: Records, run_id: str, store: StoreControl | None, now: datetime) -> Held:
    """The run's own pause spans from its events, then the store's spans."""
    own = pause_spans(records.events(run_id))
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
