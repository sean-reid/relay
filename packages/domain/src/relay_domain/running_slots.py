"""The steps the loop has running in slots, kept apart from the loop's lifecycle record.

Only the loop writes it and only the lifecycle function reads it, from an item of its own, so
every released reader of the lifecycle record loads that record unchanged.
"""

from datetime import datetime, timedelta
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import RunId
from relay_domain.lifecycle import HOST_PATTERN, RUN_ID_LENGTH, STEP_PATTERN

SLOT_LIMIT = 16
SLOT_SECONDS_LIMIT = 48 * 3600.0


class RunningSlot(Contract):
    """A step running in a slot: its run, its step, when it began, and how long it may take."""

    run_id: RunId = Field(max_length=RUN_ID_LENGTH)
    step: str = Field(pattern=STEP_PATTERN)
    started_at: UtcDatetime
    limit_seconds: float = Field(gt=0, le=SLOT_SECONDS_LIMIT, allow_inf_nan=False)

    def overdue_since(self, grace: timedelta) -> datetime:
        """When the step passed its limit and `grace`."""
        return self.started_at + timedelta(seconds=self.limit_seconds) + grace


class RunningSlots(Contract):
    """The steps running in the loop's slots on `host` as of `at`, oldest first."""

    schema_version: Literal["1.0"]
    at: UtcDatetime
    host: str = Field(pattern=HOST_PATTERN)
    slots: tuple[RunningSlot, ...] = Field(max_length=SLOT_LIMIT)

    @model_validator(mode="after")
    def _one_each(self) -> Self:
        if len({slot.run_id for slot in self.slots}) != len(self.slots):
            raise ValueError("a run has one step in a slot")
        return self
