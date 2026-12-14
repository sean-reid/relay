"""What the owner tells a task while it works, and the rules every writer keeps."""

import secrets
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from relay_domain.base import Contract
from relay_domain.credentials import credential_start
from relay_domain.events import Actor, UtcDatetime
from relay_domain.identifiers import RunId, Slug
from relay_domain.states import RunState, TaskState, is_terminal

MAX_HINT = 1000
HINT_ID_PATTERN = r"^h-[0-9a-f]{12}$"
HintId = Annotated[str, StringConstraints(pattern=HINT_ID_PATTERN)]
OPEN_STATES = frozenset(
    {
        TaskState.PENDING,
        TaskState.READY,
        TaskState.RUNNING,
        TaskState.VERIFYING,
        TaskState.BLOCKED,
    }
)


class HintRefusedError(ValueError):
    """A hint the rules refuse. `code` names the rule and the message says what to change."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Hint(Contract):
    """One hint of a run's task. It is delivered to one attempt, once."""

    schema_version: Literal["1.0"]
    hint_id: HintId
    run_id: RunId
    task_id: Slug
    text: str = Field(min_length=1, max_length=MAX_HINT)
    given_by: Actor
    given_at: UtcDatetime
    delivered_to: str | None = None
    delivered_at: UtcDatetime | None = None
    version: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _delivered_together(self) -> Self:
        if (self.delivered_to is None) != (self.delivered_at is None):
            raise ValueError("a delivered hint carries the attempt and the time")
        return self

    @property
    def delivered(self) -> bool:
        return self.delivered_to is not None


def new_id() -> str:
    return f"h-{secrets.token_hex(6)}"


def checked(text: str) -> str:
    """The text trimmed, or a refusal naming the problem."""
    cleaned = text.strip()
    if not cleaned:
        raise HintRefusedError("empty_hint", "A hint needs some text.")
    if len(cleaned) > MAX_HINT:
        raise HintRefusedError(
            "hint_too_long", f"A hint is at most {MAX_HINT} characters; this one is {len(cleaned)}."
        )
    found = credential_start(cleaned)
    if found is not None:
        raise HintRefusedError(
            "hint_has_credential",
            f"The text has something that looks like a credential, starting {found!r}. "
            "A hint never holds a secret, so say where to find it instead.",
        )
    return cleaned


def open_for_hints(task_id: str, state: TaskState | None, run_state: RunState) -> None:
    """Refuse a hint to a task that is done or split, or in a run that has ended. A task with no
    record has not started."""
    if is_terminal(run_state):
        raise HintRefusedError(
            "task_not_running", f"The run is {run_state.value}, so a hint would reach nothing."
        )
    if state is None or state in OPEN_STATES:
        return
    if state is TaskState.SPLITTING:
        raise HintRefusedError(
            "task_split", f"Task {task_id} was split into steps; give the hint to one of them."
        )
    raise HintRefusedError(
        "task_not_running",
        f"Task {task_id} is {state.value}, so it takes no more work and a hint would reach nothing.",
    )
