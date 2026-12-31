"""The record of what was sent to the owner's phone, one delivery per message key."""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime

KEY_PATTERN = r"^[a-z]+(/[A-Za-z0-9][A-Za-z0-9-]*)+$"
ABOUT_RUN_SUFFIX = "-combined"
ERROR_PATTERN = r"^[A-Za-z][A-Za-z0-9_]{0,63}$"


class DeliveryState(StrEnum):
    SENT = "sent"
    FAILED = "failed"
    GIVEN_UP = "given_up"


class Delivery(Contract):
    """What happened to one message. `error` is the type name of the last failure, never its text.

    `version` counts changes, starting at 0. A sent delivery carries when it was sent and no
    error; a failed or given up one carries an error and no send time.
    """

    schema_version: Literal["1.0"]
    key: str = Field(pattern=KEY_PATTERN, max_length=300)
    kind: str = Field(pattern=r"^[a-z][a-z_]{0,39}$")
    first_tried_at: UtcDatetime
    last_tried_at: UtcDatetime
    tries: int = Field(ge=1)
    state: DeliveryState
    error: str | None = Field(default=None, pattern=ERROR_PATTERN)
    sent_at: UtcDatetime | None = None
    version: int = Field(ge=0)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.last_tried_at < self.first_tried_at:
            raise ValueError("the last try is not before the first")
        sent = self.state is DeliveryState.SENT
        if sent != (self.sent_at is not None):
            raise ValueError("a delivery has a send time exactly when it was sent")
        if sent and self.error is not None:
            raise ValueError("a sent delivery has no error")
        if not sent and self.error is None:
            raise ValueError("a delivery that was not sent names its error")
        return self


class Cutover(Contract):
    """The moment a notifier first started on a store. Nothing before it is announced."""

    schema_version: Literal["1.0"]
    at: UtcDatetime


@dataclass(frozen=True)
class Sent:
    pass


@dataclass(frozen=True)
class Failed:
    """A failed send, named by the exception's type, never by its text."""

    error: str

    def __post_init__(self) -> None:
        if re.fullmatch(ERROR_PATTERN, self.error) is None:
            raise ValueError("an error is a type name")


type Outcome = Sent | Failed
