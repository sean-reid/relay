"""The release the loop runs, kept apart from the loop's lifecycle record.

Only the loop writes it and only `relay-cloud update` reads it, from an item of its own, so every
released reader of the lifecycle record loads that record unchanged.
"""

from typing import Literal

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.lifecycle import HOST_PATTERN, RELEASE_PATTERN


class RunningRelease(Contract):
    """The loop on `host` began running `release` at `at`."""

    schema_version: Literal["1.0"]
    release: str = Field(pattern=RELEASE_PATTERN)
    host: str = Field(pattern=HOST_PATTERN)
    at: UtcDatetime
