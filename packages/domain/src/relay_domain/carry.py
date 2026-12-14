"""`attachments/carry.json`: the tasks of an earlier run a new run takes over, and why the rest run."""

import hashlib
from collections.abc import Sequence
from decimal import Decimal
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.acceptance import AcceptanceManifest
from relay_domain.base import Contract
from relay_domain.bundle import BundleFile
from relay_domain.hashing import manifest_hash
from relay_domain.identifiers import CommitId, RunId, Sha256, Slug
from relay_domain.loading import explain, load_json
from relay_domain.manifest import RunManifest
from relay_domain.money import Usd
from relay_domain.tasks import CarriedFrom, CheckRecord, KeptBundle, TaskRecord

CARRY_FILE = "attachments/carry.json"
CARRY_MAX_BYTES = 1 << 20
MAX_TASKS = 200
NO_PROTECTED = hashlib.sha256(b"[]").hexdigest()
AGAIN = "run agentctl prepare --from-run again"
UNTRIED = (
    "The carried commits were not tried against this source; that is checked when the run "
    "starts, and a task that doesn't merge runs instead."
)
UNINSTALLED = (
    "Each carried task's dependencies are compared when the run starts, and a task whose lock "
    "changed runs instead."
)


class CarriedTask(Contract):
    """A task of the new run taken over from `source`, whose commit the earlier run kept in
    `bundle`. `spent_usd` is what the earlier run settled on it, for the owner to read."""

    id: Slug
    source: CarriedFrom
    bundle: KeptBundle
    spent_usd: Usd | None = None


class EarlierRun(Contract):
    """What deciding a carry reads of an earlier run: its inputs, its task records, where each
    accepted task's commit came from (`origins`, fingerprints left empty) and what each settled
    on (`spent_usd`). No bundle bytes."""

    run_id: RunId
    manifest: RunManifest
    acceptance: AcceptanceManifest
    files: tuple[BundleFile, ...]
    tasks: tuple[TaskRecord, ...] = Field(max_length=MAX_TASKS)
    origins: dict[Slug, CarriedFrom] = Field(default_factory=dict)
    spent_usd: dict[Slug, Usd] = Field(default_factory=dict)


class OpenTask(Contract):
    """A task that runs. `changed` is set when the earlier run had it accepted and something
    here, named by `reason`, reopens it."""

    id: Slug
    reason: str = Field(min_length=1, max_length=500)
    changed: bool = False


def schema_of(
    carried: tuple[CarriedTask, ...], merge_untried: bool
) -> Literal["1.0", "1.1", "1.2"]:
    """The schema version a record with these carried tasks has: 1.2 when a carried check records
    its dependencies, else 1.1 when the commits were not tried, else 1.0."""
    if any(check.dependency_digest for item in carried for check in item.source.checks):
        return "1.2"
    return "1.1" if merge_untried else "1.0"


def unrecorded(checks: Sequence[CheckRecord], wanted: Sequence[str]) -> bool:
    """Whether some check of `wanted` has no record of the install it ran against."""
    recorded = {check.check_id for check in checks if check.dependency_digest is not None}
    return not set(wanted) <= recorded


class CarryRecord(Contract):
    schema_version: Literal["1.0", "1.1", "1.2"]
    from_run: RunId
    commit: CommitId
    acceptance_sha256: Sha256
    manifest_sha256: Sha256
    carried: tuple[CarriedTask, ...] = Field(max_length=MAX_TASKS)
    open: tuple[OpenTask, ...] = Field(max_length=MAX_TASKS)
    merge_untried: bool = False
    protected_sha256: Sha256 | None = None

    @model_validator(mode="after")
    def _once(self) -> Self:
        if self.schema_version != schema_of(self.carried, self.merge_untried):
            raise ValueError(
                "schema_version is 1.2 when a carried check records its dependencies, else 1.1 "
                "when merge_untried is set, else 1.0"
            )
        ids = [item.id for item in self.carried] + [item.id for item in self.open]
        if len(set(ids)) != len(ids):
            raise ValueError("a task is listed twice")
        return self


def open_ceiling_usd(manifest: RunManifest, carried: set[str]) -> Decimal:
    """The gross ceiling less the budgets of the tasks carried."""
    held = sum((task.model_budget_usd for task in manifest.tasks if task.id in carried), Decimal(0))
    return manifest.budget.gross_ceiling_usd - held


def carry_problems(
    data: bytes, manifest: RunManifest, acceptance_sha256: str, protected_sha256: str
) -> list[str]:
    """Why a carry record describes some other handoff than `manifest`, or is not one.
    `protected_sha256` is the hash of the protected paths the repository's notes add now."""
    if len(data) > CARRY_MAX_BYTES:
        return [f"{CARRY_FILE} is over {CARRY_MAX_BYTES} bytes; {AGAIN}"]
    try:
        record = CarryRecord.model_validate(load_json(data.decode("utf-8")))
    except ValueError as error:
        return [f"{CARRY_FILE}: {explain(error)}; {AGAIN}"]
    problems = [
        f"{CARRY_FILE} describes {what} {theirs}, not {ours}; {AGAIN}"
        for what, theirs, ours in (
            ("commit", record.commit, manifest.source.commit),
            ("acceptance.json sha256", record.acceptance_sha256, acceptance_sha256),
            ("manifest hash", record.manifest_sha256, manifest_hash(manifest)),
            (
                "notes' protected paths",
                record.protected_sha256 or NO_PROTECTED,
                protected_sha256 or NO_PROTECTED,
            ),
        )
        if theirs != ours
    ]
    listed = sorted([item.id for item in record.carried] + [item.id for item in record.open])
    if listed != sorted(task.id for task in manifest.tasks):
        problems.append(f"{CARRY_FILE} does not list the tasks of the run; {AGAIN}")
    return problems
