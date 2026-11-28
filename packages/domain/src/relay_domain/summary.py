"""What a run's card shows: task counts, settled spend, and what holds the run up."""

from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import RunId
from relay_domain.money import Usd
from relay_domain.states import TaskState


class RunSummary(Contract):
    """A stored digest of one run, rewritten whenever a task or the run moves.

    `tasks` counts every `TaskState`, zeros included. `settled_usd` is the sum of the settled
    cost in the evidence of the run's attempts. `blocker` is one sentence, or None.
    """

    schema_version: Literal["1.0"]
    run_id: RunId
    tasks: dict[TaskState, int]
    attempts: int = Field(ge=0)
    settled_usd: Usd
    blocker: str | None = None
    updated_at: UtcDatetime

    @model_validator(mode="after")
    def _counts_every_state(self) -> Self:
        if set(self.tasks) != set(TaskState) or any(count < 0 for count in self.tasks.values()):
            raise ValueError("tasks holds a count of zero or more for every task state")
        return self
