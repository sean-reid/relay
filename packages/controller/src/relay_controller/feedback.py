"""What the next attempt of a task is told: the checks earlier attempts failed, their notes,
and the owner's answers, each bounded."""

import re
from collections.abc import Sequence

from relay_controller.held_out import MAX_FEEDBACK_LINE_CHARS, MAX_FEEDBACK_LINES
from relay_controller.worker import Answered, Feedback
from relay_domain.acceptance import CheckOutcome
from relay_domain.questions import Question
from relay_domain.states import AttemptState, FailureCategory
from relay_domain.tasks import AttemptRecord

FEEDBACK_ATTEMPTS = 3
FEEDBACK_ENTRY_LINES = MAX_FEEDBACK_LINES
FEEDBACK_LINE_CHARS = MAX_FEEDBACK_LINE_CHARS
NOTES = 2
NOTE_CHARS = 2000
ANSWERS = 10
QUESTION_CHARS = 1000
ANSWER_CHARS = 2000
HELD_OPEN = "Held-out check output, for the owner only:"
HELD_CLOSE = "End of the held-out check output."
OWNER_ONLY = re.compile(re.escape(HELD_OPEN) + r".*?(?:" + re.escape(HELD_CLOSE) + r"|\Z)", re.S)
ATTEMPT_ENTRY = "attempt"
EARLIER_ENTRY = "earlier-attempts"


def clip(text: str, limit: int) -> str:
    """`text`, or its first `limit` characters followed by a marker saying how many were cut."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]} [{len(text) - limit} more characters cut]"


def worker_safe(text: str) -> str:
    """`text` without the held-out check output a question shows only its owner."""
    return OWNER_ONLY.sub("", text)


def asked(attempt: AttemptRecord) -> bool:
    """Whether the attempt ended, rejected, by asking the owner, which is not a failure to learn
    from. An attempt whose ask was never recorded as rejected did not reach the owner."""
    return (
        attempt.state is AttemptState.REJECTED
        and attempt.result is not None
        and attempt.result.asks
    )


NOT_THE_WORKERS = (CheckOutcome.PASSED, CheckOutcome.NOT_RUN, CheckOutcome.ENVIRONMENT_ERROR)


def failures(attempt: AttemptRecord, for_worker: bool = False) -> tuple[Feedback, ...]:
    """The failing checks of one attempt, one entry each, with one line per failing id.

    An attempt that failed without a check verdict has one entry holding its detail. For the
    worker, an attempt the infrastructure failed says nothing about its work, and a check that
    did not run or hit a fault of the environment says nothing either.
    """
    if asked(attempt):
        return ()
    if for_worker and attempt.failure_category is FailureCategory.INFRASTRUCTURE:
        return ()
    skipped = NOT_THE_WORKERS if for_worker else (CheckOutcome.PASSED,)
    entries = tuple(
        Feedback(
            attempt=attempt.number,
            check_id=check.check_id,
            lines=tuple(check.detail.splitlines()) or (check.outcome.value,),
        )
        for check in attempt.checks
        if check.outcome not in skipped
    )
    if entries or not attempt.detail or (for_worker and attempt.checks):
        return entries
    return (
        Feedback(
            attempt=attempt.number,
            check_id=ATTEMPT_ENTRY,
            lines=tuple(attempt.detail.splitlines()),
        ),
    )


def _bounded(entry: Feedback) -> Feedback:
    lines = [clip(line, FEEDBACK_LINE_CHARS) for line in entry.lines[:FEEDBACK_ENTRY_LINES]]
    cut = len(entry.lines) - FEEDBACK_ENTRY_LINES
    if cut > 0:
        lines.append(f"[{cut} more lines cut]")
    return entry.model_copy(update={"lines": tuple(lines)})


def history(attempts: Sequence[AttemptRecord]) -> tuple[Feedback, ...]:
    """The failures of the last few rejected attempts, oldest first.

    A first entry says how many earlier rejected attempts are left out.
    """
    failed = [found for attempt in attempts if (found := failures(attempt, for_worker=True))]
    kept = tuple(_bounded(entry) for found in failed[-FEEDBACK_ATTEMPTS:] for entry in found)
    left = failed[:-FEEDBACK_ATTEMPTS]
    if not left:
        return kept
    said = Feedback(
        attempt=left[-1][0].attempt,
        check_id=EARLIER_ENTRY,
        lines=(f"{len(left)} earlier attempts not shown",),
    )
    return (said, *kept)


def notes(attempts: Sequence[AttemptRecord]) -> tuple[str, ...]:
    """The `next_context` of the last attempts that left one, oldest first."""
    left = [
        attempt.result.next_context
        for attempt in attempts
        if attempt.result is not None and attempt.result.next_context.strip()
    ]
    return tuple(clip(note, NOTE_CHARS) for note in left[-NOTES:])


def answers(questions: Sequence[Question]) -> tuple[Answered, ...]:
    """The last answered questions of a task, oldest first.

    A first entry with no answer says how many earlier ones are left out.
    """
    given = [question for question in questions if question.answer is not None]
    kept = tuple(
        Answered(
            question=clip(worker_safe(question.text), QUESTION_CHARS),
            answer=clip(question.answer or "", ANSWER_CHARS),
        )
        for question in given[-ANSWERS:]
    )
    left = len(given) - len(kept)
    if left <= 0:
        return kept
    return (Answered(question=f"{left} earlier answers not shown", answer=""), *kept)


def earlier_failure(attempts: Sequence[AttemptRecord]) -> AttemptRecord | None:
    """The attempt before the last that the last is compared with for the stuck rule.

    Attempts that never reached a verdict (a crash, a timeout, a fence, any infrastructure
    failure) are passed over. An attempt that asked the owner ends the search: what the owner
    said changed the task, so nothing before it counts.
    """
    for attempt in reversed(attempts[:-1]):
        if asked(attempt):
            return None
        reached = attempt.state is AttemptState.REJECTED
        if reached and attempt.failure_category is not FailureCategory.INFRASTRUCTURE:
            return attempt
    return None


def repeats(earlier: AttemptRecord, latest: AttemptRecord) -> bool:
    """Whether `latest` failed exactly the checks `earlier` did, with the same lines."""
    first, second = failures(earlier), failures(latest)
    shape = [(entry.check_id, entry.lines) for entry in first]
    return (
        bool(first)
        and first[0].check_id != ATTEMPT_ENTRY
        and shape == [(entry.check_id, entry.lines) for entry in second]
    )
