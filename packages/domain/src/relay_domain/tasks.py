"""Task, attempt, and candidate records, and the versioned move every record makes."""

from datetime import datetime
from typing import Any, Literal, overload
from uuid import UUID

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer

from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.base import Contract
from relay_domain.events import (
    Actor,
    EntityKind,
    Event,
    IllegalTransitionError,
    StaleVersionError,
    UtcDatetime,
    transition,
)
from relay_domain.identifiers import CommitId, RelativePath, RunId, Sha256, Slug, VersionedRef
from relay_domain.leases import Lease
from relay_domain.questions import QuestionId
from relay_domain.results import TaskResult
from relay_domain.review import ReviewRecord
from relay_domain.runs import RunRecord
from relay_domain.splitting import SplitPlan
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState

REUSED_FROM = "reused from attempt"


class CheckRecord(Contract):
    """One check as the verifier ran it. `output` is an evidence path inside the run.

    `input_digest` is set by the controller on a Lean check whose inputs it could all account
    for: one sha256 over everything the verification read. `fingerprint` is the check's
    fingerprint in the bundle the run was submitted with. `dependency_digest` is the install digest
    of the check's environment in the run that recorded it."""

    check_id: Slug
    version: int = Field(ge=1)
    adapter: CheckAdapter
    outcome: CheckOutcome
    commit: CommitId
    argv: tuple[str, ...] = ()
    exit_status: int | None = None
    detail: str = ""
    output: RelativePath | None = None
    output_sha256: Sha256 | None = None
    held_out: bool = False
    input_digest: Sha256 | None = None
    fingerprint: Sha256 | None = None
    dependency_digest: Sha256 | None = None

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A record without a digest or a fingerprint serializes as before the fields existed."""
        data: dict[str, Any] = handler(self)
        for name in ("input_digest", "fingerprint", "dependency_digest"):
            if data.get(name) is None:
                data.pop(name, None)
        return data


class KeptBundle(Contract):
    """A git bundle of an accepted task's commit, or of a rejected attempt's: its name within the run, and what it must read back as."""

    name: RelativePath
    size: int = Field(ge=0)
    sha256: Sha256


class CarriedFrom(Contract):
    """Where a task accepted without running came from: the attempt of an earlier run that was
    accepted, the commit it produced and the base that commit was built on, and the fingerprints
    and check records that attempt was accepted under."""

    run_id: RunId
    task_id: Slug
    attempt_id: str = Field(min_length=1)
    commit: CommitId
    base_commit: CommitId
    fingerprint: Sha256
    check_fingerprints: dict[Slug, Sha256]
    checks: tuple[CheckRecord, ...] = ()


class TaskRecord(Contract):
    schema_version: Literal["1.0"]
    run_id: RunId
    task_id: Slug
    input_revision: Sha256
    state: TaskState
    version: int = Field(ge=0)
    attempts: int = Field(default=0, ge=0)
    semantic_attempts: int = Field(default=0, ge=0)
    infrastructure_retries: int = Field(default=0, ge=0)
    disk_holds: int = Field(default=0, ge=0)
    short_holds: int = Field(default=0, ge=0)
    base_cuts: int = Field(default=0, ge=0)
    lease: Lease | None = None
    accepted_commit: CommitId | None = None
    bundle: KeptBundle | None = None
    carried: CarriedFrom | None = None
    joined_by: Slug | None = None
    allowed_plan: str | None = None
    reopened: str | None = Field(default=None, min_length=1, max_length=500)
    blocker: str = ""
    rung: int = Field(default=0, ge=0)
    updated_at: UtcDatetime

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A record with no kept bundle, origin, join, reopen reason, disk or short hold, or base cut
        serializes as before those fields existed."""
        data: dict[str, Any] = handler(self)
        for name in ("bundle", "carried", "joined_by", "allowed_plan", "reopened"):
            if data.get(name) is None:
                data.pop(name, None)
        for name in ("disk_holds", "short_holds", "base_cuts"):
            if not data.get(name):
                data.pop(name, None)
        return data


class AttemptRecord(Contract):
    schema_version: Literal["1.0"]
    run_id: RunId
    task_id: Slug
    attempt_id: str = Field(min_length=1)
    number: int = Field(ge=1)
    input_revision: Sha256
    state: AttemptState
    version: int = Field(ge=0)
    holder: str = Field(min_length=1)
    fencing_token: int = Field(ge=1)
    base_commit: CommitId
    result: TaskResult | None = None
    checks: tuple[CheckRecord, ...] = ()
    failure_category: FailureCategory | None = None
    detail: str = ""
    route_policy: VersionedRef | None = None
    rung: int = Field(default=0, ge=0)
    plan: SplitPlan | None = None
    review: ReviewRecord | None = None
    bundle: KeptBundle | None = None
    satisfied_earlier: bool = False
    updated_at: UtcDatetime

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A record with no plan, no review, no kept bundle and no earlier satisfaction
        serializes as before those fields existed."""
        data: dict[str, Any] = handler(self)
        for name in ("plan", "review", "bundle"):
            if data.get(name) is None:
                data.pop(name, None)
        if not data.get("satisfied_earlier"):
            data.pop("satisfied_earlier", None)
        return data


@overload
def attempt_route_policy(attempt: AttemptRecord, task_policy: str) -> str: ...
@overload
def attempt_route_policy(attempt: AttemptRecord, task_policy: str | None) -> str | None: ...
def attempt_route_policy(attempt: AttemptRecord, task_policy: str | None) -> str | None:
    """The policy the attempt ran under: its own, else its task's manifest policy."""
    return attempt.route_policy or task_policy


class Integration(Contract):
    task_id: Slug
    attempt_id: str = Field(min_length=1)
    candidate_commit: CommitId
    head: CommitId


class CandidateRecord(Contract):
    """The run branch: what was integrated into it, in order, and the checks on the result.

    `base_cuts` counts the judgements in a row in which a snapshot check was cut short.
    `disk_holds` counts its checks in a row that were stopped for a short disk they were blamed
    for, `short_holds` those nothing accounts for, and the `warm_` and `install_` pairs do the same
    for the Lean warm step and the dependency install. `cut_question` is the question the run waits
    on once any count was too high."""

    schema_version: Literal["1.0"]
    run_id: RunId
    base_commit: CommitId
    head: CommitId
    integrated: tuple[Integration, ...] = ()
    checks: tuple[CheckRecord, ...] = ()
    base_cuts: int = Field(default=0, ge=0)
    disk_holds: int = Field(default=0, ge=0)
    short_holds: int = Field(default=0, ge=0)
    warm_disk_holds: int = Field(default=0, ge=0)
    warm_short_holds: int = Field(default=0, ge=0)
    install_disk_holds: int = Field(default=0, ge=0)
    install_short_holds: int = Field(default=0, ge=0)
    cut_question: QuestionId | None = None

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A record with no cut and no hold serializes as before these fields existed."""
        data: dict[str, Any] = handler(self)
        for name in (
            "base_cuts",
            "disk_holds",
            "short_holds",
            "warm_disk_holds",
            "warm_short_holds",
            "install_disk_holds",
            "install_short_holds",
        ):
            if not data.get(name):
                data.pop(name, None)
        if data.get("cut_question") is None:
            data.pop("cut_question", None)
        return data


def advance[R: (RunRecord, TaskRecord, AttemptRecord)](
    record: R,
    target: RunState | TaskState | AttemptState,
    *,
    stored_version: int,
    stored: R | None = None,
    actor: Actor,
    at: datetime,
    event_id: UUID,
    rationale: str,
    evidence: tuple[str, ...] = (),
) -> tuple[R, Event]:
    """Move a record to `target`, keeping the other changes the caller made to it.

    `record.version` is the version the caller read; `stored_version` is what the store
    holds now. They differ when someone else moved the record in between. A pending task may
    move to pending only to set a `reopened` that differs from the one in `stored`.
    """
    if record.version != stored_version:
        raise StaleVersionError(record.version, stored_version)
    if (
        isinstance(record, TaskRecord)
        and record.state is TaskState.PENDING
        and target is TaskState.ACCEPTED
        and (record.carried is None or record.accepted_commit is None)
    ):
        raise IllegalTransitionError(EntityKind.TASK, record.state.value, target.value)
    if isinstance(record, TaskRecord) and (
        (
            record.state is TaskState.SPLITTING
            and target is TaskState.ACCEPTED
            and (record.joined_by is None or record.accepted_commit is None)
        )
        or (target is TaskState.SPLITTING and record.accepted_commit is not None)
        or (
            record.state in (TaskState.BLOCKED, TaskState.PENDING)
            and target is TaskState.SPLITTING
            and record.allowed_plan is None
        )
    ):
        raise IllegalTransitionError(EntityKind.TASK, record.state.value, target.value)
    records_reopen = (
        isinstance(record, TaskRecord)
        and record.state is TaskState.PENDING
        and target is TaskState.PENDING
        and record.reopened is not None
        and isinstance(stored, TaskRecord)
        and stored.reopened != record.reopened
    )
    task_id = None if isinstance(record, RunRecord) else record.task_id
    attempt_id = record.attempt_id if isinstance(record, AttemptRecord) else None
    event = _event(
        record.state,
        target,
        version=record.version,
        event_id=event_id,
        at=at,
        actor=actor,
        run_id=record.run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        input_revision=record.input_revision,
        rationale=rationale,
        evidence=evidence,
        same_state=records_reopen,
    )
    changes = {"state": target, "version": event.new_version, "updated_at": at}
    return record.model_copy(update=changes), event


def _event(
    current: RunState | TaskState | AttemptState,
    target: RunState | TaskState | AttemptState,
    *,
    version: int,
    event_id: UUID,
    at: datetime,
    actor: Actor,
    run_id: str,
    task_id: str | None,
    attempt_id: str | None,
    input_revision: str,
    rationale: str,
    evidence: tuple[str, ...],
    same_state: bool = False,
) -> Event:
    if type(current) is not type(target):
        raise TypeError(f"{type(target).__name__} is not a state of this record")
    if same_state:
        return Event(
            event_id=event_id,
            at=at,
            actor=actor,
            entity=EntityKind.TASK,
            run_id=run_id,
            task_id=task_id,
            input_revision=input_revision,
            prior_state=current.value,
            new_state=target.value,
            prior_version=version,
            new_version=version + 1,
            rationale=rationale,
            evidence=evidence,
        )
    _, _, event = transition(
        current=current,  # type: ignore[type-var]
        target=target,
        version=version,
        expected_version=version,
        event_id=event_id,
        at=at,
        actor=actor,
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        input_revision=input_revision,
        rationale=rationale,
        evidence=evidence,
    )
    return event
