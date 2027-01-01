"""What a worker says about an attempt while it runs: numbers, times and a step, never text."""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal

from pydantic import ConfigDict, Field

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import RunId, Slug
from relay_domain.states import AttemptState

WRITE_EVERY = timedelta(seconds=15)
# An attempt with nothing new to say still writes this often, so silence means the host is gone.
REPEAT_EVERY = timedelta(seconds=60)
STALE_AFTER = timedelta(seconds=150)
# The attempt states a live record speaks for.
UNDER_WAY = (AttemptState.CLAIMED, AttemptState.RUNNING)


class LiveStep(StrEnum):
    WORKING = "working"
    PLANNING = "planning"
    REVIEWING = "reviewing"
    FINISHED = "finished"


class LiveStatus(Contract):
    """The latest word on a task's attempt, replaced in place and left `finished` when it ends."""

    # The worker and the API are different releases; a key a newer one adds is skipped.
    model_config = ConfigDict(extra="ignore", frozen=True)

    schema_version: Literal["1.0"]
    run_id: RunId
    task_id: Slug
    attempt: int = Field(ge=1)
    step: LiveStep
    started_at: UtcDatetime
    at: UtcDatetime
    last_request_at: UtcDatetime | None = None
    calling: bool = False
    requests: int = Field(ge=0)
    spent_nanos: int = Field(ge=0)

    def stale(self, now: datetime) -> bool:
        return now - self.at > STALE_AFTER
