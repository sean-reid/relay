"""The owner's request to publish a run that passed its checks."""

from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.events import Actor, UtcDatetime
from relay_domain.identifiers import RunId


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
