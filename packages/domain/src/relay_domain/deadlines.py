"""A run's deadline as a function of when it was submitted and how long it was held.

Time the owner was being waited on and time the run was paused, its own or with the whole
store, do not count against the deadline.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta

from relay_domain.control import Span
from relay_domain.events import EntityKind, Event
from relay_domain.questions import Question
from relay_domain.states import RunState


def waited(questions: Iterable[Question], now: datetime, holds: Iterable[Span] = ()) -> timedelta:
    """The time up to `now` that the run was held: waiting on the owner, or paused.

    Each question holds the run from when it was asked until it was answered, or until `now`
    while it is pending. Each hold span runs from its start to its end, or to `now` while its
    end is None. Overlapping time counts once. A span that ends before it starts, or starts
    after `now`, adds nothing.
    """
    spans = sorted(
        (start, stop)
        for start, stop in (
            *((q.asked_at, min(q.answered_at or now, now)) for q in questions),
            *((start, min(end or now, now)) for start, end in holds),
        )
        if start < stop
    )
    total = timedelta(0)
    end: datetime | None = None
    for start, stop in spans:
        if end is None or start > end:
            total += stop - start
            end = stop
        elif stop > end:
            total += stop - end
            end = stop
    return total


def effective_deadline(
    submitted_at: datetime,
    deadline_hours: int,
    questions: Iterable[Question],
    now: datetime,
    holds: Iterable[Span] = (),
) -> datetime:
    """The submitted time, plus the hours the manifest allows, plus the time the run was held.

    Time held before the run was submitted is not counted.
    """
    since = tuple(
        (max(start, submitted_at), end) for start, end in holds if end is None or end > submitted_at
    )
    return submitted_at + timedelta(hours=deadline_hours) + waited(questions, now, since)


def expired(
    submitted_at: datetime,
    deadline_hours: int,
    questions: Iterable[Question],
    now: datetime,
    holds: Iterable[Span] = (),
) -> bool:
    """Whether the deadline has passed. It cannot while a question asked by `now` is pending
    or a hold that has started by `now` has not ended."""
    asked = tuple(questions)
    held = tuple(holds)
    if any(q.pending and q.asked_at <= now for q in asked):
        return False
    if any(start <= now and (end is None or end > now) for start, end in held):
        return False
    return now >= effective_deadline(submitted_at, deadline_hours, asked, now, held)


def pause_spans(events: Iterable[Event]) -> tuple[Span, ...]:
    """The spans a run was paused, from its own events: each move into paused opens one and
    each move out of it closes one. A run still paused ends with an open span."""
    moves = sorted((event for event in events if event.entity is EntityKind.RUN), key=_version)
    spans: list[Span] = []
    opened: datetime | None = None
    for event in moves:
        if event.new_state == RunState.PAUSED.value and opened is None:
            opened = event.at
        elif event.prior_state == RunState.PAUSED.value and opened is not None:
            spans.append((opened, event.at))
            opened = None
    if opened is not None:
        spans.append((opened, None))
    return tuple(spans)


def _version(event: Event) -> int:
    return event.new_version
