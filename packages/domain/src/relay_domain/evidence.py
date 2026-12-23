"""One attempt's evidence record, and the arithmetic every reader of spend shares."""

from typing import Annotated

from pydantic import Field

from relay_domain.base import Contract

Nanos = Annotated[int, Field(strict=True, ge=0)]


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
    rung: int = Field(default=0, ge=0)
    detail: str = ""
    marker: str = ""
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
    peak_memory_bytes: int | None = Field(default=None, ge=0)
    peak_anon_bytes: int | None = Field(default=None, ge=0)
    peak_file_bytes: int | None = Field(default=None, ge=0)
    cpu_seconds: float | None = Field(default=None, ge=0)
    tokens_per_minute: int | None = Field(default=None, ge=0)
    rate_limits: dict[str, str] = Field(default_factory=dict)
    rate_limit_waits: int = Field(default=0, ge=0)
    stop_reason: str | None = None
    session_subtype: str | None = None
    responses: int | None = None
    output_limit_responses: int | None = None
    session_text: str = ""
    log: str = ""

    @property
    def spent_nanos(self) -> int:
        """What the attempt counts against a limit: its settled cost plus the funds it holds."""
        return self.ledger_nanos + self.held_nanos

    @property
    def escalated(self) -> bool:
        """Whether the attempt drew on the run's escalation pool, not on its task's budget."""
        return self.rung > 0

    def counts_toward(self, month: str, *, unstamped: bool = True) -> bool:
        """Whether the record is in `month`; a record with no month is in it when `unstamped`."""
        return self.month == month or (self.month is None and unstamped)
