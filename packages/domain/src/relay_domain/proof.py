"""The proof `relay-controller prove --json` prints and the scoping record `agentctl scope` keeps."""

from enum import StrEnum
from typing import Literal

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.identifiers import CommitId, Sha256, Slug
from relay_domain.manifest import TaskKind
from relay_domain.money import Usd
from relay_domain.routes import SMALL_CODE, STANDARD_CODE, TOP_CODE

PROOF_SCHEMA_VERSION = "2.0"
SCOPING_SCHEMA_VERSION = "1.0"
SCOPING_FILE = "attachments/scoping.json"
SCOPING_MAX_BYTES = 256 * 1024
REASON_CHARS = 300

TIERS = {SMALL_CODE: "small", STANDARD_CODE: "standard", TOP_CODE: "top"}


class Strength(StrEnum):
    STRONG = "strong"
    ADEQUATE = "adequate"
    WEAK = "weak"
    GUARD = "guard"
    UNPROVEN = "unproven"


Classification = Literal["fails", "passes", "wrong_reason", "not_executed"]
Tier = Literal["small", "standard", "top"]
ChosenBy = Literal["owner", "default", "advice"]


class ProofCheck(Contract):
    id: Slug
    kind: str
    classification: Classification
    strength: Strength
    guard: bool
    exit_status: int | None
    reason: str = Field(max_length=REASON_CHARS)
    seconds: float = Field(ge=0)
    caution: str | None
    advice: str | None
    structure: str | None = None


class ProofTask(Contract):
    id: Slug
    strength: Strength
    strength_reason: str = Field(max_length=REASON_CHARS)
    checks: tuple[ProofCheck, ...]


class ProofDocument(Contract):
    """What `relay-controller prove --json` prints, and `agentctl scope` reads."""

    schema_version: Literal["2.0"]
    commit: CommitId
    acceptance_sha256: Sha256
    manifest_sha256: Sha256
    proven: bool
    tasks: tuple[ProofTask, ...]


class ScopedCheck(Contract):
    id: Slug
    kind: str
    classification: Classification
    strength: Strength
    guard: bool
    exit_status: int | None
    caution: str | None


class ScopedTask(Contract):
    id: Slug
    kind: TaskKind
    tier: Tier | None
    route_policy: str
    model_budget_usd: Usd
    chosen_by: ChosenBy
    strength: Strength
    strength_reason: str = Field(max_length=REASON_CHARS)
    checks: tuple[ScopedCheck, ...]


class ScopingRecord(Contract):
    """`attachments/scoping.json`: how a handoff was scoped and what proving it found."""

    schema_version: Literal["1.0"]
    commit: CommitId
    acceptance_sha256: Sha256
    manifest_sha256: Sha256
    proven: bool
    tasks: tuple[ScopedTask, ...]
