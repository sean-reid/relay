"""What the next attempt of a task is told: the checks earlier attempts failed, their notes,
and the owner's answers."""

from collections.abc import Sequence

from relay_controller.worker import Answered, Feedback
from relay_domain.acceptance import CheckOutcome
from relay_domain.questions import Question
from relay_domain.results import ResultStatus
from relay_domain.tasks import AttemptRecord

NOTES = 2
ATTEMPT_ENTRY = "attempt"


def asked(attempt: AttemptRecord) -> bool:
    """Whether the attempt ended by asking the owner, which is not a failure to learn from."""
    result = attempt.result
    return result is not None and (result.status is ResultStatus.BLOCKED or result.needs_owner)


def failures(attempt: AttemptRecord) -> tuple[Feedback, ...]:
    """The failing checks of one attempt, one entry each, with one line per failing id.

    An attempt that failed without a check verdict has one entry holding its detail.
    """
    if asked(attempt):
        return ()
    entries = tuple(
        Feedback(
            attempt=attempt.number,
            check_id=check.check_id,
            lines=tuple(check.detail.splitlines()) or (check.outcome.value,),
        )
        for check in attempt.checks
        if check.outcome is not CheckOutcome.PASSED
    )
    if entries or not attempt.detail:
        return entries
    return (
        Feedback(
            attempt=attempt.number,
            check_id=ATTEMPT_ENTRY,
            lines=tuple(attempt.detail.splitlines()),
        ),
    )


def history(attempts: Sequence[AttemptRecord]) -> tuple[Feedback, ...]:
    return tuple(entry for attempt in attempts for entry in failures(attempt))


def notes(attempts: Sequence[AttemptRecord]) -> tuple[str, ...]:
    """The `next_context` of the last attempts that left one, oldest first."""
    left = [
        attempt.result.next_context
        for attempt in attempts
        if attempt.result is not None and attempt.result.next_context.strip()
    ]
    return tuple(left[-NOTES:])


def answers(questions: Sequence[Question]) -> tuple[Answered, ...]:
    return tuple(
        Answered(question=question.text, answer=question.answer)
        for question in questions
        if question.answer is not None
    )


def repeats(earlier: AttemptRecord, latest: AttemptRecord) -> bool:
    """Whether `latest` failed exactly the checks `earlier` did, with the same lines."""
    first, second = failures(earlier), failures(latest)
    shape = [(entry.check_id, entry.lines) for entry in first]
    return (
        bool(first)
        and first[0].check_id != ATTEMPT_ENTRY
        and shape == [(entry.check_id, entry.lines) for entry in second]
    )
