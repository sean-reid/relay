"""The stopped notices the lifecycle function owes the owner, kept apart from its recoveries.

Only the function reads this, from an item of its own, so the recoveries record keeps the shape
every released function loads.
"""

from datetime import timedelta
from typing import Literal

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime

OWED_LIMIT = 10
OWED_KEPT = timedelta(hours=48)


class Owed(Contract):
    """The stop made at `at` of the boot that began at `launched_at`, whose notice has not been
    confirmed sent. `tries` counts the times it was sent again."""

    launched_at: UtcDatetime
    at: UtcDatetime
    tries: int = Field(ge=0, le=100)


class OwedNotices(Contract):
    """The stops whose notice is owed, oldest first. `version` counts writes, starting at 0."""

    schema_version: Literal["1.0"]
    version: int = Field(ge=0)
    entries: tuple[Owed, ...] = Field(max_length=OWED_LIMIT)
