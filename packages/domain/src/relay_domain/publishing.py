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


OPENED_LATE = "A pull request is open at "


def late_problem(url: str, what: str) -> str:
    """The problem recorded on a request whose pull request is open for a run that ended or is
    being cancelled."""
    return f"{OPENED_LATE}{url}, but {what} before that was recorded; close it"


def opened_late(request: PublishRequest | None) -> bool:
    """Whether the request records a pull request left open on a run that ended."""
    return request is not None and (request.problem or "").startswith(OPENED_LATE)
