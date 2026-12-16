"""The run record a submission creates, and the move that queues it."""

from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints

from relay_domain.base import Contract
from relay_domain.bundle import BundleIndex
from relay_domain.events import Actor, Event, UtcDatetime, transition
from relay_domain.identifiers import BranchName, CommitId, Repository, RunId, Sha256, Slug
from relay_domain.manifest import RunManifest
from relay_domain.money import Usd
from relay_domain.states import RunState

IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,255}$")]


class RunRecord(Contract):
    """A submitted run: the inputs it is bound to and where it stands."""

    schema_version: Literal["1.0"]
    run_id: RunId
    idempotency_key: IdempotencyKey
    project_id: Slug
    repository: Repository
    source_commit: CommitId
    target_branch: BranchName
    input_revision: Sha256
    manifest_sha256: Sha256
    budget_total_usd: Usd
    breaker_model_usd: Usd | None = None
    state: RunState
    version: int = Field(ge=0)
    submitted_at: UtcDatetime
    updated_at: UtcDatetime
    deadline_at: UtcDatetime


def queue(
    manifest: RunManifest,
    index: BundleIndex,
    *,
    run_id: str,
    idempotency_key: str,
    actor: Actor,
    at: datetime,
    event_id: UUID,
) -> tuple[RunRecord, Event]:
    """Queue verified inputs as a run. The bundle's content hash is the run's input revision."""
    state, version, event = transition(
        current=RunState.READY,
        target=RunState.QUEUED,
        version=0,
        expected_version=0,
        event_id=event_id,
        at=at,
        actor=actor,
        run_id=run_id,
        input_revision=index.content_sha256,
        rationale="the owner submitted this exact revision",
        evidence=(f"inputs/{index.content_sha256}",),
    )
    record = RunRecord(
        schema_version="1.0",
        run_id=run_id,
        idempotency_key=idempotency_key,
        project_id=manifest.project_id,
        repository=manifest.source.repository,
        source_commit=manifest.source.commit,
        target_branch=manifest.source.target_branch,
        input_revision=index.content_sha256,
        manifest_sha256=index.manifest_sha256,
        budget_total_usd=manifest.budget.gross_ceiling_usd,
        breaker_model_usd=manifest.budget.breaker_model_usd,
        state=state,
        version=version,
        submitted_at=at,
        updated_at=at,
        deadline_at=at + timedelta(hours=manifest.execution.deadline_hours),
    )
    return record, event
