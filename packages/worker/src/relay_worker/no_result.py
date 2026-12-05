"""Telling an agent session that finished without a result from one that crashed."""

from relay_domain.results import ResultStatus
from relay_worker.models import Report, SessionFile

NO_RESULT_EXIT = 1
FINISHED = "success"
MODEL_ENDINGS = ("error_max_turns", "error_max_structured_output_retries")
NEXT_TIME = (
    "Return the result as the structured report when you stop, and put long work in files, "
    "not in the reply."
)
SMALLER_STEPS = (
    "A single reply was too long and was cut off. Write the proof or the change in smaller "
    "steps: put each part in a file as you go, and keep every reply well under the output limit."
)


def ended_without_result(status: int | None, session: SessionFile | None) -> bool:
    """Whether a process that gave no result got there through the model's own session.

    That is the agent's exit for a final message with no structured output, where the SDK
    reports no error or a turn or retry limit, and no failing API call. A kill, any other exit
    status, a missing or partial session record, or an error of the SDK, the transport, or the
    API is a crash.
    """
    if status != NO_RESULT_EXIT or session is None or session.api_error_status is not None:
        return False
    if session.subtype == FINISHED:
        return session.is_error is False and not session.errors
    return session.subtype in MODEL_ENDINGS


def cut_at_output_limit(status: int | None, session: SessionFile | None) -> bool:
    """Whether the session ended because a single reply ran past the output maximum.

    The agent records the error of its latest reply, so a reply that was cut and then followed by
    another that was not does not count. A process that exited zero gave a result.
    """
    return status not in (0, None) and session is not None and session.output_limit_error is True


def over_the_limit(session: SessionFile, limit: int) -> Report:
    """The report of an attempt a too long reply ended: a failed attempt that says what to change."""
    count = session.turns
    turns = "" if count is None else f" after {count} turn{'' if count == 1 else 's'}"
    return Report(
        status=ResultStatus.FAILED,
        summary=(
            f"a single reply was longer than the {limit} token output limit, so the session "
            f"ended{turns} with no result"
        ),
        checks_claimed=(),
        uncertainties=(),
        proposed_decisions=(),
        next_context=SMALLER_STEPS,
    )


def reason(session: SessionFile) -> str:
    """What happened, in words, from what the session record holds."""
    count = session.turns
    turns = "" if count is None else f" after {count} turn{'' if count == 1 else 's'}"
    if session.subtype == "error_max_turns":
        said = f"the session reached its turn limit{turns} with no result"
    elif session.subtype == "error_max_structured_output_retries":
        said = f"the session could not give a valid result{turns}"
    else:
        said = f"the session ended{turns} with no result"
    if session.output_limit_responses and session.responses:
        said += (
            f"; {session.output_limit_responses} of {session.responses} responses "
            "stopped at the output limit"
        )
    return said


def failure(session: SessionFile) -> Report:
    """The report of an attempt the model's session ended without a result."""
    return Report(
        status=ResultStatus.FAILED,
        summary=reason(session),
        checks_claimed=(),
        uncertainties=(),
        proposed_decisions=(),
        next_context=NEXT_TIME,
    )
