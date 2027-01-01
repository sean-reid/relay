"""The owner's request to publish a run that passed its checks."""

from datetime import datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.backoff import FIRST_BACKOFF
from relay_domain.base import Contract
from relay_domain.events import Actor, UtcDatetime
from relay_domain.identifiers import RunId
from relay_domain.runs import RunRecord


class PublishRequest(Contract):
    """Asks the machine holding the run's repository to open its pull request.

    `problem` is null while the request waits and holds one sentence once an attempt failed.
    """

    schema_version: Literal["1.0"]
    run_id: RunId
    requested_by: Actor
    requested_at: UtcDatetime
    run_version: int = Field(ge=0)
    problem: str | None = Field(default=None, min_length=1, max_length=500)
    attempted_at: UtcDatetime | None = None

    @model_validator(mode="after")
    def _attempted(self) -> Self:
        if (self.problem is None) != (self.attempted_at is None):
            raise ValueError("a failed attempt carries both its problem and its time")
        return self

    @property
    def pending(self) -> bool:
        return self.problem is None


def current_request(request: PublishRequest | None, run: RunRecord) -> PublishRequest | None:
    """`request` when it was made at the run's current version."""
    return request if request is not None and request.run_version == run.version else None


def retry_not_before(request: PublishRequest | None) -> datetime | None:
    """The earliest a failed request is tried again when nothing slows it further."""
    if request is None or request.attempted_at is None:
        return None
    return request.attempted_at + FIRST_BACKOFF


# A problem that ends like this is one relay does not try again by itself.
WAITS_FOR_OWNER = "relay waits for Try again."
# The same, for a run no Try again can publish.
HAND_OFF_AGAIN = "Cancel it and hand off again."


def awaits_owner(problem: str | None) -> bool:
    """Whether the request failed in a way only its owner can change."""
    return problem is not None and problem.endswith((WAITS_FOR_OWNER, HAND_OFF_AGAIN))


OPENED_LATE = "A pull request is open at "
MERGED_LATE = "A pull request was merged at "
UNCHECKED_LATE = "I couldn't check GitHub for a pull request of this run."
LATE_PREFIXES = (OPENED_LATE, MERGED_LATE, UNCHECKED_LATE)


def late_problem(url: str, what: str, merged: bool = False) -> str:
    """The problem recorded on a request whose pull request exists for a run that ended or is
    being cancelled: open, so the owner closes it, or already merged."""
    if merged:
        return f"{MERGED_LATE}{url}, but {what} before that was recorded"
    return f"{OPENED_LATE}{url}, but {what} before that was recorded; close it"


def unchecked_problem(branch: str) -> str:
    """The problem recorded when GitHub could not be asked whether a pull request exists."""
    return f"{UNCHECKED_LATE} If one is open from branch {branch}, close it."


def is_late_problem(problem: str | None) -> bool:
    """Whether `problem` is one of the sentences above."""
    return problem is not None and problem.startswith(LATE_PREFIXES)


def opened_late(request: PublishRequest | None) -> bool:
    """Whether the request records a pull request that may be left on a run that ended."""
    return request is not None and is_late_problem(request.problem)
