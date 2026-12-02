"""What a classification model said, before a run started, about the tier each task needs."""

from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import RunId, Slug, VersionedRef


class NoAdvice(StrEnum):
    NOT_LISTED = "not_listed"
    NO_KEY = "no_key"
    UNAVAILABLE = "unavailable"
    DEADLINE = "deadline"
    REFUSED = "refused"
    UNUSABLE = "unusable"
    BRIEF = "brief"
    NO_CODE_TASKS = "no_code_tasks"
    FAILED = "failed"


class Unasked(StrEnum):
    DOCUMENTATION = "documentation"
    TOO_MANY_TASKS = "too_many_tasks"


REASON_TEXT: dict[NoAdvice, str] = {
    NoAdvice.NOT_LISTED: "not asked: the repository is not on the list",
    NoAdvice.NO_KEY: "not asked: no key is configured",
    NoAdvice.UNAVAILABLE: "asked, nothing came back: the service was unavailable",
    NoAdvice.DEADLINE: "asked, nothing came back: the deadline passed",
    NoAdvice.REFUSED: "asked, nothing came back: the service refused the request",
    NoAdvice.UNUSABLE: "asked, nothing usable came back: the answer broke the contract",
    NoAdvice.BRIEF: "not asked: the bundle's brief could not be read or is not its brief file",
    NoAdvice.NO_CODE_TASKS: "not asked: the run has no code or proof task",
    NoAdvice.FAILED: "not asked: the question could not be prepared",
}


class TierEstimate(Contract):
    """The probability that the tier's route policy produces an accepted result for the task."""

    task_id: Slug
    policy: VersionedRef
    probability: float = Field(ge=0, le=1)


class UnaskedTask(Contract):
    task_id: Slug
    why: Unasked


class AdviceUsage(Contract):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cost_nanos: int = Field(ge=0)
    latency_seconds: float = Field(ge=0)
    attempts: int = Field(ge=1)


class AdviceRecord(Contract):
    """The advice asked for one run when it was submitted, written once and never changed.

    Either `reason` says why there is none, or `model`, `estimates` and `usage` hold the answer.
    `brief_cut` says the brief was cut before it was sent, and `unasked` the tasks no question
    was asked about.
    """

    schema_version: Literal["1.0"]
    run_id: RunId
    asked_at: UtcDatetime
    wording_version: str = Field(min_length=1)
    model: str | None = None
    estimates: tuple[TierEstimate, ...] = ()
    usage: AdviceUsage | None = None
    reason: NoAdvice | None = None
    brief_cut: bool = False
    unasked: tuple[UnaskedTask, ...] = ()

    @model_validator(mode="after")
    def _one_or_the_other(self) -> Self:
        answered = bool(self.model and self.estimates and self.usage)
        empty = not (self.model or self.estimates or self.usage)
        if (self.reason is None) != answered or (self.reason is not None and not empty):
            raise ValueError("a record holds an answer or the reason for none, and not both")
        keys = [(estimate.task_id, estimate.policy) for estimate in self.estimates]
        if len(set(keys)) != len(keys):
            raise ValueError("an estimate is given twice for one task and tier")
        return self
