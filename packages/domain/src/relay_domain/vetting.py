"""The record `relay-controller vet` keeps as `attachments/vetting.json`: each requirement of a
handoff and the checks that enforce it, and what each proof statement evaluates to on the
instances its owner listed."""

from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.acceptance import AcceptanceManifest, CheckAdapter
from relay_domain.base import Contract
from relay_domain.hashing import manifest_hash
from relay_domain.identifiers import CommitId, Sha256, Slug
from relay_domain.loading import explain, load_json
from relay_domain.manifest import RunManifest

VETTING_SCHEMA_VERSION: Literal["1.0"] = "1.0"
VETTING_FILE = "attachments/vetting.json"
VETTING_MAX_BYTES = 256 * 1024
MAX_TASKS = 200
AGAIN = "run relay-controller vet again"
NOT_LISTED = "no requirements listed"


class VettedCheck(Contract):
    id: Slug
    held_out: bool


class TracedRequirement(Contract):
    id: Slug
    text: str
    checks: tuple[VettedCheck, ...] = Field(min_length=1)


class UncoveredRequirement(Contract):
    id: Slug
    text: str


InstanceVerdict = Literal["true", "false", "undecidable", "error"]
MAX_DETAIL_CHARS = 300


class InstanceResult(Contract):
    args: str
    expect: bool
    result: InstanceVerdict
    detail: str = Field(default="", max_length=MAX_DETAIL_CHARS)

    @property
    def disagrees(self) -> bool:
        """Whether the statement evaluated to the opposite of what its owner expected."""
        return self.result in ("true", "false") and (self.result == "true") != self.expect


class VettedStatement(Contract):
    """A proof task's statement beside the sentence it formalizes, and its evaluations. `note`
    says why the instances were not evaluated when `evaluated` is false."""

    task: Slug
    source: str | None = None
    statement: str | None = Field(default=None, max_length=1000)
    has_hypotheses: bool = False
    evaluated: bool
    note: str = Field(default="", max_length=MAX_DETAIL_CHARS)
    instances: tuple[InstanceResult, ...] = ()

    @model_validator(mode="after")
    def _evaluated(self) -> Self:
        if self.evaluated and self.note:
            raise ValueError("an evaluated statement has no note")
        if not self.evaluated and any(item.result != "error" for item in self.instances):
            raise ValueError("a statement that was not evaluated has only errors")
        return self


class VettedTask(Contract):
    id: Slug
    requirements: tuple[TracedRequirement, ...]
    untraced: tuple[VettedCheck, ...]


class VettingRecord(Contract):
    """What the owner stated the work must do, and which checks hold it to each statement."""

    schema_version: Literal["1.0"]
    commit: CommitId
    acceptance_sha256: Sha256
    manifest_sha256: Sha256
    requirements_listed: bool
    uncovered: tuple[UncoveredRequirement, ...]
    tasks: tuple[VettedTask, ...] = Field(max_length=MAX_TASKS)
    statements: tuple[VettedStatement, ...] = Field(default=(), max_length=MAX_TASKS)

    @model_validator(mode="after")
    def _listed(self) -> Self:
        if not self.requirements_listed and (self.uncovered or self.tasks):
            raise ValueError("a record with no requirements lists none of them")
        if self.requirements_listed and not self.tasks:
            raise ValueError("a record with requirements traces at least one task")
        ids = [task.id for task in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("the record lists a task twice")
        named = [item.task for item in self.statements]
        if len(set(named)) != len(named):
            raise ValueError("the record lists a statement twice")
        return self


def vet(
    manifest: RunManifest,
    acceptance: AcceptanceManifest,
    acceptance_sha256: str,
    statements: tuple[VettedStatement, ...] = (),
) -> VettingRecord:
    """Trace each requirement to the checks that cover it, task by task, and keep `statements`."""
    commit = manifest.source.commit
    manifest_sha256 = manifest_hash(manifest)
    defined = {check.id: check for check in acceptance.checks}
    covered = {name for check in acceptance.checks for name in check.covers}
    tasks = []
    for task in manifest.tasks if acceptance.requirements else ():
        mine = [defined[name] for name in task.acceptance_checks if name in defined]
        traced = tuple(
            TracedRequirement(
                id=item.id,
                text=item.text,
                checks=tuple(VettedCheck(id=c.id, held_out=c.held_out is not None) for c in found),
            )
            for item in acceptance.requirements
            if (found := [c for c in mine if item.id in c.covers])
        )
        untraced = tuple(
            VettedCheck(id=c.id, held_out=c.held_out is not None)
            for c in mine
            if not c.covers and c.adapter is CheckAdapter.COMMAND
        )
        tasks.append(VettedTask(id=task.id, requirements=traced, untraced=untraced))
    return VettingRecord(
        schema_version=VETTING_SCHEMA_VERSION,
        commit=commit,
        acceptance_sha256=acceptance_sha256,
        manifest_sha256=manifest_sha256,
        requirements_listed=bool(acceptance.requirements),
        uncovered=tuple(
            UncoveredRequirement(id=item.id, text=item.text)
            for item in acceptance.requirements
            if item.id not in covered
        ),
        tasks=tuple(tasks),
        statements=statements,
    )


def _statement_flags(statement: VettedStatement) -> list[str]:
    found = []
    if not statement.evaluated and statement.instances:
        found.append(f"task {statement.task}: instances were not evaluated; {statement.note}")
    for item in statement.instances:
        who = f"task {statement.task}: instance {item.args}"
        if item.disagrees:
            wanted = "true" if item.expect else "false"
            found.append(
                f"{who} is expected {wanted} and evaluates {item.result}, "
                "so the statement may be mis-formalized"
            )
        elif item.result == "error" and statement.evaluated:
            found.append(f"{who} did not evaluate: {item.detail}")
    return found


def flags(record: VettingRecord) -> list[str]:
    """The sentences that say what a trace found wanting, none when it is complete."""
    found: list[str] = []
    if record.requirements_listed:
        found += [f"requirement {item.id} has no check that covers it" for item in record.uncovered]
        found += [
            f"task {task.id}: check {check.id} covers no requirement"
            for task in record.tasks
            for check in task.untraced
        ]
    return found + [line for item in record.statements for line in _statement_flags(item)]


def vetting_problems(data: bytes, manifest: RunManifest, acceptance_sha256: str) -> list[str]:
    """Why a vetting record describes some other handoff than `manifest`, or is not a record."""
    if len(data) > VETTING_MAX_BYTES:
        return [f"{VETTING_FILE} is over {VETTING_MAX_BYTES} bytes; {AGAIN}"]
    try:
        record = VettingRecord.model_validate(load_json(data.decode("utf-8")))
    except ValueError as error:
        return [f"{VETTING_FILE}: {explain(error)}; {AGAIN}"]
    problems = [
        f"{VETTING_FILE} describes {what} {theirs}, not {ours}; {AGAIN}"
        for what, theirs, ours in (
            ("commit", record.commit, manifest.source.commit),
            ("acceptance.json sha256", record.acceptance_sha256, acceptance_sha256),
            ("manifest hash", record.manifest_sha256, manifest_hash(manifest)),
        )
        if theirs != ours
    ]
    unknown = sorted({item.task for item in record.statements} - {t.id for t in manifest.tasks})
    if unknown:
        problems.append(f"{VETTING_FILE} names tasks the run lacks: {', '.join(unknown)}; {AGAIN}")
    if record.requirements_listed and sorted(task.id for task in record.tasks) != sorted(
        task.id for task in manifest.tasks
    ):
        problems.append(f"{VETTING_FILE} does not cover the tasks of the run; {AGAIN}")
    return problems
