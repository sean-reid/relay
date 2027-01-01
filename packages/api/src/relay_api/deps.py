"""What every route is handed: the stores, and the caller."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, Request

from relay_api.advice import Advisor
from relay_api.auth import Authenticate, Principal
from relay_api.guard import PRINCIPAL
from relay_api.nudge import Nudge, nothing
from relay_api.pass_chance import PassChance
from relay_store.bundles import Bundles
from relay_store.control import ControlRecords
from relay_store.evidence import EvidenceStore
from relay_store.evidence_digest import DigestedEvidence
from relay_store.lifecycle import LifecycleRecords
from relay_store.notes import NoteRecords
from relay_store.records import Records
from relay_store.report_held_out import Memo
from relay_store.s3 import S3Inputs


def no_key() -> str | None:
    return None


def no_list() -> frozenset[str] | None:
    return None


@dataclass(frozen=True)
class Services:
    records: Records
    inputs: S3Inputs
    evidence: EvidenceStore
    control: ControlRecords
    lifecycle: LifecycleRecords
    notes: NoteRecords
    authenticate: Authenticate
    version: str
    month_limit_usd: str | None = None
    nudge: Nudge = nothing
    advisor: Advisor | None = None
    digested: DigestedEvidence | None = None
    answer_key: Callable[[], str | None] = no_key
    pass_chance: PassChance | None = None
    bundles: Bundles | None = None
    held_out: Memo = field(default_factory=Memo)
    repositories: Callable[[], frozenset[str] | None] = no_list


def services(request: Request) -> Services:
    found: Services = request.app.state.services
    return found


def caller(request: Request) -> Principal:
    """The caller the guard authenticated before routing."""
    principal: Principal = request.scope[PRINCIPAL]
    return principal


Owner = Annotated[Principal, Depends(caller)]
Stores = Annotated[Services, Depends(services)]
