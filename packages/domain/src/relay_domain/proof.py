"""The proof `relay-controller prove --json` prints and the scoping record `agentctl scope` keeps."""

import hashlib
from collections.abc import Sequence
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, field_validator, model_validator

from relay_domain.acceptance import AcceptanceManifest, CheckAdapter
from relay_domain.base import Contract
from relay_domain.bundle import BundleFile
from relay_domain.hashing import manifest_hash
from relay_domain.held_out import landings
from relay_domain.identifiers import CommitId, Sha256, Slug
from relay_domain.loading import explain, load_json
from relay_domain.manifest import RunManifest, TaskKind
from relay_domain.money import Usd
from relay_domain.routes import SMALL_CODE, STANDARD_CODE, TOP_CODE

PROOF_SCHEMA_VERSION = "3.0"
PROOF_CAUTION_VERSION = "3.1"
PROOF_FAKES_VERSION = "3.2"
PROOF_REFACTOR_VERSION = "3.3"
SCOPING_SCHEMA_VERSION = "1.0"
SCOPING_CAUTION_VERSION = "1.1"
SCOPING_FAKES_VERSION = "1.2"
SCOPING_REFACTOR_VERSION = "1.3"
SCOPING_FILE = "attachments/scoping.json"
SCOPING_MAX_BYTES = 256 * 1024
TEXT_CHARS = 300
MAX_TASKS = 200
MAX_CHECKS_PER_TASK = 50
MAX_FAKES = 20
AGAIN = "run relay-controller prove and agentctl scope again"

TIERS = {SMALL_CODE: "small", STANDARD_CODE: "standard", TOP_CODE: "top"}


class Strength(StrEnum):
    STRONG = "strong"
    ADEQUATE = "adequate"
    WEAK = "weak"
    GUARD = "guard"
    UNPROVEN = "unproven"


PROVING = {Strength.WEAK: 0, Strength.ADEQUATE: 1, Strength.STRONG: 2}
Classification = Literal["fails", "passes", "wrong_reason", "not_executed"]
Runner = Literal["container", "local"]
Tier = Literal["small", "standard", "top"]
ChosenBy = Literal["owner", "default", "advice"]
Text = Annotated[str, StringConstraints(max_length=TEXT_CHARS, pattern=r"^[^\x00-\x1f\x7f]*$")]
ExitStatus = Annotated[int, Field(ge=-255, le=255)]


def cautioned(classification: str, caution: str | None) -> bool:
    """Whether a check carries a caution although it does not fail, which only the newer schema
    versions hold."""
    return caution is not None and classification != "fails"


def _known_version(value: object, known: tuple[str, ...]) -> object:
    """`value` when it is a version this code reads; a version after the last one it knows is
    said to be newer, not corrupt."""
    if value in known:
        return value
    try:
        wanted = tuple(int(part) for part in str(value).split("."))
        latest = tuple(int(part) for part in known[-1].split("."))
    except ValueError:
        return value
    if wanted > latest:
        raise ValueError(
            f"schema_version {value} is a newer format than this version of relay reads; "
            "update relay and run it again"
        )
    return value


class Rejects(Contract):
    """How a check fared against the trivial wrong implementations tried: the ones it failed
    with as a test, the ones that broke it some other way, and the ones it passed with."""

    rejected: int = Field(ge=0, le=MAX_FAKES)
    total: int = Field(ge=1, le=MAX_FAKES)
    errored: int = Field(default=0, ge=0, le=MAX_FAKES)
    not_run: int = Field(default=0, ge=0, le=MAX_FAKES)
    accepted: tuple[Annotated[str, StringConstraints(max_length=80)], ...] = Field(
        default=(), max_length=MAX_FAKES
    )

    @model_validator(mode="after")
    def _agree(self) -> Self:
        counted = self.rejected + self.errored + self.not_run + len(self.accepted)
        if counted != self.total:
            raise ValueError(
                "rejected, errored, not run and accepted do not add up to the fakes planned"
            )
        return self

    @property
    def summary(self) -> str:
        errored = f", {self.errored} errored" if self.errored else ""
        not_run = f", {self.not_run} not run" if self.not_run else ""
        return f"rejects {self.rejected}/{self.total - self.not_run}{errored}{not_run}"


def _accepts_a_fake(rejects: Rejects | None) -> bool:
    return rejects is not None and bool(rejects.accepted)


def _allowed(classification: str, guard: bool, rejects: Rejects | None = None) -> set[Strength]:
    if classification == "fails" and not guard:
        if _accepts_a_fake(rejects):
            return {Strength.WEAK, Strength.UNPROVEN}
        return set(PROVING)
    if classification == "passes" and guard:
        return {Strength.GUARD, Strength.UNPROVEN}
    return {Strength.UNPROVEN}


def _contradiction(
    classification: str,
    strength: Strength,
    guard: bool,
    caution: str | None,
    ok: bool | None,
    rejects: Rejects | None = None,
) -> str | None:
    if classification == "not_executed" and guard:
        return "a check that was not executed is not a guard"
    if rejects is not None and (guard or classification != "fails"):
        return "only a check that fails now and is not a guard is tried against fakes"
    if rejects is not None and not rejects.accepted and strength is Strength.UNPROVEN:
        return "a check that accepted no fake is not unproven because of them"
    if strength not in _allowed(classification, guard, rejects):
        return f"a {classification} check that is{'' if guard else ' not'} a guard is not {strength.value}"
    if caution is not None and classification == "fails" and strength is Strength.STRONG:
        return "a strong check that fails has no caution"
    if (
        ok is not None
        and classification != "not_executed"
        and ok != (strength is not Strength.UNPROVEN)
    ):
        return "ok does not agree with the strength"
    return None


class ProofCheck(Contract):
    id: Slug
    kind: CheckAdapter
    classification: Classification
    strength: Strength
    guard: bool
    ok: bool
    exit_status: ExitStatus | None
    reason: Text
    seconds: float = Field(ge=0, le=1e7)
    caution: Text | None
    advice: Text | None
    structure: Text | None = None
    rejects: Rejects | None = None

    @model_validator(mode="after")
    def _agree(self) -> Self:
        found = _contradiction(
            self.classification, self.strength, self.guard, self.caution, self.ok, self.rejects
        )
        if found is not None:
            raise ValueError(f"check {self.id}: {found}")
        return self


def _weakest(strengths: Sequence[Strength], refactor: bool = False) -> Strength:
    """The task's strength: its weakest proving check's, or on a refactor whose checks are all
    sound and include a guard, guard."""
    proving = [item for item in strengths if item in PROVING]
    if proving:
        return min(proving, key=lambda item: PROVING[item])
    if refactor and Strength.GUARD in strengths and Strength.UNPROVEN not in strengths:
        return Strength.GUARD
    return Strength.UNPROVEN


class ProofTask(Contract):
    id: Slug
    strength: Strength
    strength_reason: Text
    checks: tuple[ProofCheck, ...] = Field(min_length=1, max_length=MAX_CHECKS_PER_TASK)
    fakes: Text | None = None
    refactor: bool = False

    @model_validator(mode="after")
    def _agree(self) -> Self:
        ids = [check.id for check in self.checks]
        if len(set(ids)) != len(ids):
            raise ValueError(f"task {self.id} lists a check twice")
        if self.strength is not _weakest([check.strength for check in self.checks], self.refactor):
            raise ValueError(f"task {self.id}: its strength is not its weakest proving check's")
        return self


class ProofDocument(Contract):
    """What `relay-controller prove --json` prints, and `agentctl scope` reads."""

    schema_version: Literal["3.0", "3.1", "3.2", "3.3"]
    commit: CommitId
    acceptance_sha256: Sha256
    manifest_sha256: Sha256
    held_out_sha256: dict[Slug, Sha256]
    proven: bool
    runner: Runner | None = None
    tasks: tuple[ProofTask, ...] = Field(min_length=1, max_length=MAX_TASKS)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _readable(cls, value: object) -> object:
        return _known_version(value, ("3.0", "3.1", "3.2", "3.3"))

    @model_validator(mode="after")
    def _agree(self) -> Self:
        checks = [check for task in self.tasks for check in task.checks]
        if self.schema_version == "3.0" and any(
            cautioned(check.classification, check.caution) for check in checks
        ):
            raise ValueError(
                f"a caution on a check that does not fail needs schema {PROOF_CAUTION_VERSION}"
            )
        if self.schema_version not in (PROOF_FAKES_VERSION, PROOF_REFACTOR_VERSION) and (
            any(check.rejects is not None for check in checks)
            or any(task.fakes is not None for task in self.tasks)
        ):
            raise ValueError(f"rejects and fakes notes need schema {PROOF_FAKES_VERSION}")
        if self.schema_version != PROOF_REFACTOR_VERSION and any(
            task.refactor for task in self.tasks
        ):
            raise ValueError(f"a refactor task needs schema {PROOF_REFACTOR_VERSION}")
        ids = [task.id for task in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("the proof lists a task twice")
        if self.proven != all(check.ok for task in self.tasks for check in task.checks):
            raise ValueError("proven does not agree with the checks")
        return self


class ScopedCheck(Contract):
    id: Slug
    kind: CheckAdapter
    classification: Classification
    strength: Strength
    guard: bool
    exit_status: ExitStatus | None
    caution: Text | None
    rejects: Rejects | None = None

    @model_validator(mode="after")
    def _agree(self) -> Self:
        found = _contradiction(
            self.classification, self.strength, self.guard, self.caution, None, self.rejects
        )
        if found is not None:
            raise ValueError(f"check {self.id}: {found}")
        return self


class ScopedTask(Contract):
    id: Slug
    kind: TaskKind
    tier: Tier | None
    route_policy: str = Field(max_length=TEXT_CHARS)
    model_budget_usd: Usd
    chosen_by: ChosenBy
    strength: Strength
    strength_reason: Text
    checks: tuple[ScopedCheck, ...] = Field(min_length=1, max_length=MAX_CHECKS_PER_TASK)
    fakes: Text | None = None
    refactor: bool = False

    @model_validator(mode="after")
    def _agree(self) -> Self:
        ids = [check.id for check in self.checks]
        if len(set(ids)) != len(ids):
            raise ValueError(f"task {self.id} lists a check twice")
        if self.strength is not _weakest([check.strength for check in self.checks], self.refactor):
            raise ValueError(f"task {self.id}: its strength is not its weakest proving check's")
        return self


class ScopingRecord(Contract):
    """`attachments/scoping.json`: how a handoff was scoped and what proving it found."""

    schema_version: Literal["1.0", "1.1", "1.2", "1.3"]
    commit: CommitId
    acceptance_sha256: Sha256
    manifest_sha256: Sha256
    proven: bool
    tasks: tuple[ScopedTask, ...] = Field(min_length=1, max_length=MAX_TASKS)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _readable(cls, value: object) -> object:
        return _known_version(value, ("1.0", "1.1", "1.2", "1.3"))

    @model_validator(mode="after")
    def _unique(self) -> Self:
        checks = [check for task in self.tasks for check in task.checks]
        if self.schema_version == "1.0" and any(
            cautioned(check.classification, check.caution) for check in checks
        ):
            raise ValueError(
                f"a caution on a check that does not fail needs schema {SCOPING_CAUTION_VERSION}"
            )
        if self.schema_version not in (SCOPING_FAKES_VERSION, SCOPING_REFACTOR_VERSION) and (
            any(check.rejects is not None for check in checks)
            or any(task.fakes is not None for task in self.tasks)
        ):
            raise ValueError(f"rejects and fakes notes need schema {SCOPING_FAKES_VERSION}")
        if self.schema_version != SCOPING_REFACTOR_VERSION and any(
            task.refactor for task in self.tasks
        ):
            raise ValueError(f"a refactor task needs schema {SCOPING_REFACTOR_VERSION}")
        ids = [task.id for task in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("the record lists a task twice")
        return self


def held_out_digests(acceptance: AcceptanceManifest, files: Sequence[BundleFile]) -> dict[str, str]:
    """For each held-out check, one digest over the sorted hashes of its files in the index."""
    found: dict[str, str] = {}
    for check in acceptance.checks:
        if check.held_out is None:
            continue
        hashes = sorted(entry.sha256 for entry in landings(check, files).values())
        found[check.id] = hashlib.sha256("\n".join(hashes).encode()).hexdigest()
    return found


def coverage(manifest: RunManifest) -> list[tuple[str, tuple[str, ...]]]:
    """Each task and the sorted ids of its checks, in manifest order."""
    return [(task.id, tuple(sorted(task.acceptance_checks))) for task in manifest.tasks]


def scoping_problems(data: bytes, manifest: RunManifest, acceptance_sha256: str) -> list[str]:
    """Why a scoping record describes some other handoff than `manifest`, or is not a record."""
    if len(data) > SCOPING_MAX_BYTES:
        return [f"{SCOPING_FILE} is over {SCOPING_MAX_BYTES} bytes; {AGAIN}"]
    try:
        record = ScopingRecord.model_validate(load_json(data.decode("utf-8")))
    except ValueError as error:
        return [f"{SCOPING_FILE}: {explain(error)}; {AGAIN}"]
    problems = [
        f"{SCOPING_FILE} describes {what} {theirs}, not {ours}; {AGAIN}"
        for what, theirs, ours in (
            ("commit", record.commit, manifest.source.commit),
            ("acceptance.json sha256", record.acceptance_sha256, acceptance_sha256),
            ("manifest hash", record.manifest_sha256, manifest_hash(manifest)),
        )
        if theirs != ours
    ]
    held = [(task.id, tuple(sorted(check.id for check in task.checks))) for task in record.tasks]
    if sorted(held) != sorted(coverage(manifest)):
        problems.append(f"{SCOPING_FILE} does not cover the tasks and checks of the run; {AGAIN}")
    return problems
