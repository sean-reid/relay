"""The files the host and the sandboxed agent exchange, and what the worker keeps as evidence."""

from typing import Annotated, Any

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.results import ClaimedCheck, ProposedDecision, ResultStatus

Nanos = Annotated[int, Field(strict=True, ge=0)]
EFFORTS = ("low", "medium", "high", "xhigh", "max")


class Report(Contract):
    """What the agent reports: a task result without the commit and the artifacts, which the
    host sets."""

    status: ResultStatus
    summary: str = Field(min_length=1)
    subject: str | None = None
    checks_claimed: tuple[ClaimedCheck, ...]
    uncertainties: tuple[str, ...]
    proposed_decisions: tuple[ProposedDecision, ...]
    next_context: str


class Route(Contract):
    """Model, depth, and ceilings for one route policy."""

    model: str = Field(min_length=1)
    effort: str
    max_output_tokens: int = Field(ge=1)
    max_turns: int = Field(ge=1)


class AssignmentFile(Contract):
    """What the host writes for the agent: `assignment.json`."""

    task_id: str
    attempt: int
    goal: str
    brief: str
    writable_paths: tuple[str, ...]
    feedback: tuple[str, ...]
    model: str
    effort: str
    max_output_tokens: int
    max_turns: int
    result_schema: dict[str, Any]


class SessionFile(Contract):
    """The few numbers and short strings kept from the agent's `session.json`."""

    subtype: str | None = None
    stop_reason: str | None = None
    turns: int | None = None
    total_cost_usd: float | None = None
    usage: dict[str, int] = Field(default_factory=dict)
    errors: tuple[str, ...] = ()


class Evidence(Contract):
    """One attempt's record for the report, written whether or not the attempt succeeded."""

    run_id: str
    task_id: str
    attempt_id: str
    number: int
    model: str
    effort: str
    max_output_tokens: int
    max_turns: int
    outcome: str
    month: str | None = None
    detail: str = ""
    exit_status: int | None = None
    timed_out: bool = False
    commit: str | None = None
    subject_replaced: bool | None = None
    turns: int | None = None
    requests: int = 0
    refused: int = 0
    unresolved: int = 0
    drained: bool = True
    input_tokens: int = 0
    output_tokens: int = 0
    ledger_nanos: Nanos = 0
    ledger_usd: str = "0.00"
    held_nanos: Nanos = 0
    held_usd: str = "0.00"
    refusal_reason: str | None = None
    refusal_scope: str | None = None
    refusal_limit_usd: str | None = None
    sdk_cost_usd: float | None = None
    sdk_usage: dict[str, int] = Field(default_factory=dict)
    stop_reason: str | None = None
    session_subtype: str | None = None
    log: str = ""
