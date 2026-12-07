"""A candidate kept beside a spent budget, whose attempt stays open until its checks reach a verdict."""

from collections.abc import Sequence

from relay_domain.states import AttemptState
from relay_domain.tasks import AttemptRecord, TaskRecord

SETTLED = "its candidate was not used"


def kept(attempt: AttemptRecord) -> bool:
    """Whether the attempt handed in a candidate beside a spent budget and has no verdict yet."""
    return (
        attempt.state is AttemptState.SUBMITTED
        and attempt.result is not None
        and attempt.result.candidate_commit is not None
        and attempt.result.budget_spent
    )


def awaiting_checks(record: TaskRecord, attempts: Sequence[AttemptRecord]) -> AttemptRecord | None:
    """The task's latest attempt when it is a kept candidate."""
    last = attempts[-1] if attempts else None
    return last if last is not None and last.number == record.attempts and kept(last) else None
