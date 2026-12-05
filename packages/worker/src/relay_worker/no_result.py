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
OUTPUT_LIMIT_ERROR = "max_output_tokens"
OUTPUT_LIMIT_STOP = "max_tokens"
BILLING_ERROR = "billing_error"
SMALLER_STEPS = (
    "A single reply was too long and was cut off. Work in smaller steps: put each part in a "
    "file as you go, and keep every reply well under the output limit."
)
SMALL_CONTEXT = (
    "A reply was cut off at a model limit. Keep the working context small and work in smaller "
    "steps: read only the files you need and put each part in a file as you go."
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


def cut_at_a_limit(status: int | None, session: SessionFile | None) -> bool:
    """Whether the session ended because a reply was cut at a model limit.

    The agent records the error kind of its latest reply, so a reply that was cut and then
    followed by another that was not does not count. A process that exited zero gave a result.
    The same kind covers a reply past the output maximum, a context window that was full and a
    stream cut mid-block; `over_the_limit` says which only when the stream shows it.
    """
    return (
        status not in (0, None)
        and session is not None
        and session.reply_error == OUTPUT_LIMIT_ERROR
    )


def over_the_limit(session: SessionFile, limit: int) -> Report:
    """The report of an attempt a cut reply ended: a failed attempt that says what to change."""
    count = session.turns
    turns = "" if count is None else f" after {count} turn{'' if count == 1 else 's'}"
    if session.last_stop == OUTPUT_LIMIT_STOP:
        said = f"a single reply was longer than the {limit} token output limit"
        advice = SMALLER_STEPS
    else:
        said = "a reply was cut off at a model limit"
        advice = SMALL_CONTEXT
    return Report(
        status=ResultStatus.FAILED,
        summary=f"{said}, so the session ended{turns} with no result",
        checks_claimed=(),
        uncertainties=(),
        proposed_decisions=(),
        next_context=advice,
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
