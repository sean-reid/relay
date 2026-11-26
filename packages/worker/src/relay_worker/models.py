"""The files the host and the sandboxed agent exchange, and what the worker keeps as evidence."""

from typing import Any

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.results import Artifact, ClaimedCheck, ProposedDecision, ResultStatus

EFFORTS = ("low", "medium", "high", "xhigh", "max")


class Report(Contract):
    """What the agent reports: a task result without the commit, which only the host can make."""

    status: ResultStatus
    summary: str = Field(min_length=1)
    artifacts: tuple[Artifact, ...]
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
    """What the SDK reported, as the agent wrote it to `session.json`. Untrusted."""

    subtype: str | None = None
    is_error: bool | None = None
    stop_reason: str | None = None
    turns: int | None = None
    total_cost_usd: float | None = None
    usage: dict[str, Any] | None = None
    model_usage: dict[str, Any] | None = None
    errors: tuple[str, ...] = ()
    api_error_status: int | None = None
    tools: tuple[str, ...] = ()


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
    detail: str = ""
    exit_status: int | None = None
    timed_out: bool = False
    commit: str | None = None
    turns: int | None = None
    requests: int = 0
    refused: int = 0
    unresolved: int = 0
    drained: bool = True
    input_tokens: int = 0
    output_tokens: int = 0
    ledger_nanos: int = 0
    ledger_usd: str = "0.00"
    sdk_cost_usd: float | None = None
    sdk_usage: dict[str, Any] | None = None
    sdk_model_usage: dict[str, Any] | None = None
    stop_reason: str | None = None
    session_subtype: str | None = None
    log: str = ""
