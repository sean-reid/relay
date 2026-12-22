"""A submitted candidate whose attempt stays open until its checks reach a verdict."""

from collections.abc import Sequence

from relay_domain.states import AttemptState
from relay_domain.tasks import AttemptRecord, TaskRecord

SETTLED = "its candidate was not used"


def unchecked(attempt: AttemptRecord) -> bool:
    """Whether the attempt handed in a candidate and has no verdict yet."""
    return (
        attempt.state is AttemptState.SUBMITTED
        and attempt.result is not None
        and attempt.result.candidate_commit is not None
    )


def awaiting_checks(record: TaskRecord, attempts: Sequence[AttemptRecord]) -> AttemptRecord | None:
    """The task's latest attempt when it handed in a candidate that has no verdict yet: a kept one,
    or one whose checks the host cut off."""
    last = next((attempt for attempt in attempts if attempt.number == record.attempts), None)
    return last if last is not None and unchecked(last) else None
