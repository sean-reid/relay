"""What a worker says about an attempt while it runs: numbers, times, a step, the paths it has
changed and a short line for each recent tool call. No file content, prompt or model output."""

import unicodedata
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, ConfigDict, Field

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
# A path or a call's description, in UTF-8 bytes, so the record's size has a bound.
MAX_TEXT_BYTES = 100
MAX_PATHS = 5
MAX_CALLS = 6
# A record with every field at its bound is smaller than this: 4 DynamoDB write units.
MAX_RECORD_BYTES = 4096


def _short(value: str) -> str:
    if len(value.encode()) > MAX_TEXT_BYTES:
        raise ValueError(f"is over {MAX_TEXT_BYTES} bytes")
    if any(unicodedata.category(c).startswith("C") for c in value):
        raise ValueError("holds a control or format character")
    return value


ShortText = Annotated[str, Field(max_length=MAX_TEXT_BYTES), AfterValidator(_short)]


class ChangedPath(Contract):
    """One changed file. A binary file has no line counts."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    path: ShortText
    added: int | None = Field(ge=0, le=10**12)
    removed: int | None = Field(ge=0, le=10**12)


class Diffstat(Contract):
    """What the attempt's tree differs from its base commit by. The totals count every file;
    `paths` names the few with the most changed lines."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    files: int = Field(ge=0, le=10**12)
    added: int = Field(ge=0, le=10**12)
    removed: int = Field(ge=0, le=10**12)
    paths: tuple[ChangedPath, ...] = Field(default=(), max_length=MAX_PATHS)


class CallKind(StrEnum):
    READ = "read"
    EDIT = "edit"
    RUN = "run"
    SEARCH = "search"
    OTHER = "other"


class ToolCall(Contract):
    """One thing the agent did, in a few words."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    kind: CallKind
    text: ShortText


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
    diff: Diffstat | None = None
    # Newest first.
    calls: tuple[ToolCall, ...] = Field(default=(), max_length=MAX_CALLS)

    def stale(self, now: datetime) -> bool:
        return now - self.at > STALE_AFTER
