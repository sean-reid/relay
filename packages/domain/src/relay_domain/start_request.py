"""The time the lifecycle function last asked EC2 to start the machine, kept apart from the loop's
lifecycle record.

Only the function writes it and only the API reads it, from an item of its own, so every released
reader of the lifecycle record loads that record unchanged.
"""

from datetime import timedelta
from typing import Final, Literal

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime

START_LATE: Final = timedelta(minutes=20)
START_KEPT: Final = timedelta(hours=2)


class StartRequest(Contract):
    """EC2 accepted a start at `requested_at`. It is shown for `START_KEPT` and ignored after."""

    schema_version: Literal["1.0"]
    requested_at: UtcDatetime
