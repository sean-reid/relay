"""Audit events and the versioned transition that writes one."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID

from pydantic import AfterValidator, Field, model_validator

from relay_domain.base import Contract
from relay_domain.identifiers import RunId, Sha256, Slug
from relay_domain.states import (
    ATTEMPT_TRANSITIONS,
    RUN_TRANSITIONS,
    TASK_TRANSITIONS,
    AttemptState,
    RunState,
    TaskState,
)


def require_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != UTC.utcoffset(None):
        raise ValueError("timestamps are timezone-aware UTC")
    return value


UtcDatetime = Annotated[datetime, AfterValidator(require_utc)]


class ActorKind(StrEnum):
    OWNER = "owner"
    LINK = "link"
    DEFAULT = "default"
    API = "api"
    CONTROLLER = "controller"
    ROUTER = "router"
    WORKER = "worker"
    VERIFIER = "verifier"
    BROKER = "broker"
    LIFECYCLE = "lifecycle"


class EntityKind(StrEnum):
    RUN = "run"
    TASK = "task"
    ATTEMPT = "attempt"


class Actor(Contract):
    kind: ActorKind
    id: str = Field(min_length=1)


class Event(Contract):
    event_id: UUID
    at: UtcDatetime
    actor: Actor
    entity: EntityKind
    run_id: RunId
    task_id: Slug | None = None
    attempt_id: str | None = None
    input_revision: Sha256
    policy_version: str | None = None
    model_version: str | None = None
    prior_state: str
    new_state: str
    prior_version: int = Field(ge=0)
    new_version: int = Field(ge=1)
    rationale: str = Field(min_length=1)
    evidence: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _scoped(self) -> Self:
        if self.new_version != self.prior_version + 1:
            raise ValueError("an event advances the version by exactly one")
        if self.entity is not EntityKind.RUN and self.task_id is None:
            raise ValueError("task and attempt events name their task")
        if self.entity is EntityKind.ATTEMPT and self.attempt_id is None:
            raise ValueError("attempt events name their attempt")
        return self


class IllegalTransitionError(Exception):
    def __init__(self, entity: EntityKind, current: str, target: str) -> None:
        super().__init__(f"{entity.value} cannot move from {current} to {target}")
        self.entity = entity
        self.current = current
        self.target = target


class StaleVersionError(Exception):
    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(f"expected version {expected}, found {actual}")
        self.expected = expected
        self.actual = actual


def _allowed(current: RunState | TaskState | AttemptState) -> tuple[EntityKind, frozenset[str]]:
    if isinstance(current, RunState):
        return EntityKind.RUN, frozenset(RUN_TRANSITIONS[current])
    if isinstance(current, TaskState):
        return EntityKind.TASK, frozenset(TASK_TRANSITIONS[current])
    return EntityKind.ATTEMPT, frozenset(ATTEMPT_TRANSITIONS[current])


def transition[S: (RunState, TaskState, AttemptState)](
    *,
    current: S,
    target: S,
    version: int,
    expected_version: int,
    event_id: UUID,
    at: datetime,
    actor: Actor,
    run_id: str,
    input_revision: str,
    rationale: str,
    task_id: str | None = None,
    attempt_id: str | None = None,
    policy_version: str | None = None,
    model_version: str | None = None,
    evidence: tuple[str, ...] = (),
    same_state: bool = False,
) -> tuple[S, int, Event]:
    """Move an entity to a new state, returning the state, the next version, and the event.

    `version` is the stored version the caller just read. The caller persists the new state,
    the new version, and the event in one conditional write keyed on `expected_version`; that
    write, not this function, is what defeats a concurrent writer.
    """
    if version != expected_version:
        raise StaleVersionError(expected_version, version)
    entity, allowed = _allowed(current)
    if target not in allowed and not (same_state and target == current):
        raise IllegalTransitionError(entity, current.value, target.value)
    event = Event(
        event_id=event_id,
        at=at,
        actor=actor,
        entity=entity,
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        input_revision=input_revision,
        policy_version=policy_version,
        model_version=model_version,
        prior_state=current.value,
        new_state=target.value,
        prior_version=version,
        new_version=version + 1,
        rationale=rationale,
        evidence=evidence,
    )
    return target, version + 1, event
