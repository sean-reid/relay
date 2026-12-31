"""`attachments/carry.json`: the tasks of an earlier run a new run takes over, and why the rest run."""

import hashlib
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, Self

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from relay_domain.acceptance import AcceptanceManifest
from relay_domain.base import Contract, known_version
from relay_domain.bundle import BundleFile
from relay_domain.commandline import relay_command
from relay_domain.hashing import manifest_hash
from relay_domain.identifiers import CommitId, RunId, Sha256, Slug
from relay_domain.loading import explain, load_json
from relay_domain.manifest import RunManifest
from relay_domain.money import Usd
from relay_domain.splitting import SplitPlan, share_of
from relay_domain.tasks import CarriedFrom, CheckRecord, KeptBundle, TaskRecord

CARRY_FILE = "attachments/carry.json"
CARRY_MAX_BYTES = 1 << 20
MAX_TASKS = 200
MAX_SPLITS = 50
NO_PROTECTED = hashlib.sha256(b"[]").hexdigest()
AGAIN = f"run {relay_command('prepare')} --from-run again"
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
    plans: dict[Slug, SplitPlan] = Field(
        default_factory=dict,
        description="The plan each split task of the run was accepted with, by the task's id.",
    )

    @model_serializer(mode="wrap")
    def _omit_no_plans(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A run with no plans serializes as it did before the field existed."""
        data: dict[str, Any] = handler(self)
        if not data.get("plans"):
            data.pop("plans", None)
        return data


class OpenTask(Contract):
    """A task that runs. `changed` is set when the earlier run had it accepted and something
    here, named by `reason`, reopens it."""

    id: Slug
    reason: str = Field(min_length=1, max_length=500)
    changed: bool = False


class CarriedSplit(Contract):
    """A task the earlier run split, which this run splits by the same plan. `fingerprint` is the
    task's own, the same in both runs. `carried` are the sub-tasks taken over, `open` the ones
    that run; the plan's join is a sub-task like the others and the task's approved checks stay
    on it."""

    parent: Slug
    plan: SplitPlan
    fingerprint: Sha256
    carried: tuple[CarriedTask, ...] = Field(min_length=1, max_length=MAX_TASKS)
    open: tuple[OpenTask, ...] = Field(max_length=MAX_TASKS)

    @model_validator(mode="after")
    def _sub_tasks(self) -> Self:
        names = [self.plan.task_id(sub) for sub in self.plan.tasks]
        listed = [item.id for item in self.carried] + [item.id for item in self.open]
        if sorted(listed) != sorted(names):
            raise ValueError(f"a split of {self.parent} does not list the sub-tasks of its plan")
        if self.plan.budget_usd is None:
            raise ValueError(f"the plan of {self.parent} has no budget")
        return self


def schema_of(
    carried: tuple[CarriedTask, ...], merge_untried: bool, splits: tuple[CarriedSplit, ...] = ()
) -> Literal["1.0", "1.1", "1.2", "1.3"]:
    """The schema version a record with these carried tasks has: 1.3 when it splits a task, else
    1.2 when a carried check records its dependencies, else 1.1 when the commits were not tried,
    else 1.0."""
    if splits:
        return "1.3"
    if any(check.dependency_digest for item in carried for check in item.source.checks):
        return "1.2"
    return "1.1" if merge_untried else "1.0"


def unrecorded(checks: Sequence[CheckRecord], wanted: Sequence[str]) -> bool:
    """Whether some check of `wanted` has no record of the install it ran against."""
    recorded = {check.check_id for check in checks if check.dependency_digest is not None}
    return not set(wanted) <= recorded


class CarryRecord(Contract):
    schema_version: Literal["1.0", "1.1", "1.2", "1.3"]
    from_run: RunId
    commit: CommitId
    acceptance_sha256: Sha256
    manifest_sha256: Sha256
    carried: tuple[CarriedTask, ...] = Field(max_length=MAX_TASKS)
    open: tuple[OpenTask, ...] = Field(max_length=MAX_TASKS)
    merge_untried: bool = False
    protected_sha256: Sha256 | None = None
    splits: tuple[CarriedSplit, ...] = Field(default=(), max_length=MAX_SPLITS)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _readable(cls, value: object) -> object:
        return known_version(value, ("1.0", "1.1", "1.2", "1.3"))

    @model_serializer(mode="wrap")
    def _omit_no_splits(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A record that splits nothing serializes as it did before the field existed."""
        data: dict[str, Any] = handler(self)
        if not data.get("splits"):
            data.pop("splits", None)
        return data

    @model_validator(mode="after")
    def _once(self) -> Self:
        if self.schema_version != schema_of(self.every_carried(), self.merge_untried, self.splits):
            raise ValueError(
                "schema_version is 1.3 when a task is split, else 1.2 when a carried check "
                "records its dependencies, else 1.1 when merge_untried is set, else 1.0"
            )
        ids = [item.id for item in self.every_carried()] + [item.id for item in self.every_open()]
        if len(set(ids)) != len(ids):
            raise ValueError("a task is listed twice")
        reopened = {item.id for item in self.open}
        if lost := sorted(split.parent for split in self.splits if split.parent not in reopened):
            raise ValueError(f"split tasks {', '.join(lost)} are not open")
        return self

    def every_carried(self) -> tuple[CarriedTask, ...]:
        """The tasks taken over, the sub-tasks of split tasks included."""
        return (*self.carried, *(item for split in self.splits for item in split.carried))

    def every_open(self) -> tuple[OpenTask, ...]:
        """The tasks that run, the sub-tasks of split tasks included."""
        return (*self.open, *(item for split in self.splits for item in split.open))

    def shares(self) -> dict[str, Decimal]:
        """The budget of each sub-task taken over."""
        return {
            item.id: share_of(split.plan.budget_usd, split.plan)
            for split in self.splits
            if split.plan.budget_usd is not None
            for item in split.carried
        }


def open_ceiling_usd(
    manifest: RunManifest, carried: set[str], shares: Mapping[str, Decimal] | None = None
) -> Decimal:
    """The gross ceiling less the budgets of the tasks carried. `shares` holds the budget of each
    carried sub-task, which comes out of its split task's budget."""
    held = sum((task.model_budget_usd for task in manifest.tasks if task.id in carried), Decimal(0))
    held += sum((amount for name, amount in (shares or {}).items() if name in carried), Decimal(0))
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
        said = explain(error)
        return [f"{CARRY_FILE}: {said}" + ("" if "newer format" in said else f"; {AGAIN}")]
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
