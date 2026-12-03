"""One deadline for a whole tick, enforced through every client's own timeouts.

The function's limit is 30 seconds. A tick gets 24 of them: a connect timeout and the sleep before
a retry can run past the deadline, and the log line and the return need the rest.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from relay_store.budget import remaining, request_budget
from relay_store.errors import StoreError

TICK_SECONDS = 24.0
MIN_CALL_SECONDS = 0.25


class TickDeadlineError(StoreError):
    """The tick's time ran out before a call could be made."""


@contextmanager
def tick_budget(seconds: float | None = None) -> Iterator[None]:
    """`seconds` for the work inside, or what is left of an enclosing budget if that is less."""
    own = TICK_SECONDS if seconds is None else seconds
    left = remaining()
    with request_budget(own if left is None else min(own, left)):
        yield


def refuse_late_call(**_: object) -> None:
    """Refuse a call that would start with less than `MIN_CALL_SECONDS` left."""
    left = remaining()
    if left is not None and left < MIN_CALL_SECONDS:
        raise TickDeadlineError("the tick ran out of time")


def bound_attempt(*, request: Any, **_: object) -> None:
    """Before each attempt of a call, retries included: refuse it when the budget is spent, and
    cap its read timeout by the time left."""
    left = remaining()
    if left is None:
        return
    if left < MIN_CALL_SECONDS:
        raise TickDeadlineError("the tick ran out of time")
    context = request.context
    configured = getattr(context.get("client_config"), "read_timeout", None)
    context["read_timeout"] = left if configured is None else min(left, configured)
