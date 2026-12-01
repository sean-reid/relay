"""What the owner wants of a run, and of every run in a store.

The owner writes a request; the controller applies it later by moving the run. Nothing here
moves a run.
"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.events import Actor, ActorKind, UtcDatetime
from relay_domain.identifiers import RunId
from relay_domain.states import RUN_TRANSITIONS, RunState, is_terminal

type Span = tuple[datetime, datetime | None]


class Wanted(StrEnum):
    PAUSED = "paused"
    RUNNING = "running"
    CANCELLED = "cancelled"


class RunControl(Contract):
    """The owner's latest wish for one run. `version` counts changes, starting at 0."""

    schema_version: Literal["1.0"]
    run_id: RunId
    wanted: Wanted
    requested_by: Actor
    requested_at: UtcDatetime
    version: int = Field(ge=0)


class StoreControl(Contract):
    """Whether every run in the store is held, and every span the store was held for.

    `spans` pairs when a pause started with when it ended, null while it lasts. They are in
    order and never overlap. The last one is open exactly when `paused` is true.
    """

    schema_version: Literal["1.0"]
    paused: bool
    changed_by: Actor
    changed_at: UtcDatetime
    spans: tuple[tuple[UtcDatetime, UtcDatetime | None], ...] = ()
    version: int = Field(ge=0)

    @model_validator(mode="after")
    def _spans(self) -> Self:
        previous: datetime | None = None
        for index, (start, end) in enumerate(self.spans):
            if previous is not None and start < previous:
                raise ValueError("spans are in order and do not overlap")
            if end is None:
                if index != len(self.spans) - 1:
                    raise ValueError("only the last span can be open")
                previous = start
            else:
                if end < start:
                    raise ValueError("a span ends after it starts")
                previous = end
        if self.paused != (bool(self.spans) and self.spans[-1][1] is None):
            raise ValueError("a span is open exactly when the store is paused")
        return self


NEVER_PAUSED = StoreControl(
    schema_version="1.0",
    paused=False,
    changed_by=Actor(kind=ActorKind.LIFECYCLE, id="default"),
    changed_at=datetime(1970, 1, 1, tzinfo=UTC),
    version=0,
)


def pending(control: RunControl | None, run_state: RunState) -> bool:
    """Whether the controller still has to move the run to carry out `control`."""
    if control is None:
        return False
    match control.wanted:
        case Wanted.PAUSED:
            return not is_terminal(run_state) and run_state is not RunState.PAUSED
        case Wanted.RUNNING:
            return run_state is RunState.PAUSED
        case Wanted.CANCELLED:
            return not is_terminal(run_state)


def applicable(wanted: RunControl | None, state: RunState) -> bool:
    """Whether the controller has to and can move the run as asked now.

    A pause stays pending on a run in a state paused cannot be entered from, until it reaches one.
    """
    if wanted is None or not pending(wanted, state):
        return False
    return wanted.wanted is not Wanted.PAUSED or RunState.PAUSED in RUN_TRANSITIONS[state]
