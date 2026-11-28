"""A run's deadline as a function of when it was submitted and how long the owner kept it waiting."""

from collections.abc import Iterable
from datetime import datetime, timedelta

from relay_domain.questions import Question


def waited(questions: Iterable[Question], now: datetime) -> timedelta:
    """The time up to `now` that the owner was being waited on.

    Each question holds the run from when it was asked until it was answered, or until `now`
    while it is pending. Overlapping waits count once. A question answered before it was
    asked, or asked after `now`, adds nothing.
    """
    spans = sorted(
        (q.asked_at, min(q.answered_at or now, now))
        for q in questions
        if q.asked_at < min(q.answered_at or now, now)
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
) -> datetime:
    """The submitted time, plus the hours the manifest allows, plus the time waited on the owner."""
    return submitted_at + timedelta(hours=deadline_hours) + waited(questions, now)


def expired(
    submitted_at: datetime,
    deadline_hours: int,
    questions: Iterable[Question],
    now: datetime,
) -> bool:
    """Whether the deadline has passed. It cannot while a question asked by `now` is pending."""
    held = tuple(questions)
    if any(q.pending and q.asked_at <= now for q in held):
        return False
    return now >= effective_deadline(submitted_at, deadline_hours, held, now)
