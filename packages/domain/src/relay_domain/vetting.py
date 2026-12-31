"""The record `relay vet` keeps as `attachments/vetting.json`: each requirement of a
handoff and the checks that enforce it, and what each proof statement evaluates to on the
instances its owner listed."""

from decimal import Decimal
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.acceptance import AcceptanceManifest, CheckAdapter
from relay_domain.base import Contract
from relay_domain.commandline import relay_command
from relay_domain.hashing import manifest_hash
from relay_domain.identifiers import CommitId, Sha256, Slug
from relay_domain.loading import explain, load_json
from relay_domain.manifest import RunManifest
from relay_domain.money import Usd
from relay_domain.vetting_mutate import MutatedTask, Omitted, mutate_flags, omitted_flags
from relay_domain.vetting_wrong import WrongTask, wrong_flags

VETTING_SCHEMA_VERSION: Literal["1.0"] = "1.0"
VETTING_FILE = "attachments/vetting.json"
VETTING_MAX_BYTES = 256 * 1024
MAX_TASKS = 200
AGAIN = f"run {relay_command('vet')} again"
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


AttemptOutcome = Literal["proved", "not_proved", "not_stated", "not_tried"]
Reading = Literal["negation_proved", "proved", "neither", "not_tried"]


class ProofAttempt(Contract):
    """One short attempt by a cheap model to prove a statement, or its negation. A proof counts
    only when it passed the checks of the task; `not_stated` means the negation did not elaborate
    as a statement equal to the negation of the original, and `not_tried` that no attempt ran."""

    outcome: AttemptOutcome
    turns: int = Field(default=0, ge=0)
    proof_lines: int = Field(default=0, ge=0)
    spent_usd: Usd = Decimal("0")
    detail: str = Field(default="", max_length=MAX_DETAIL_CHARS)

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.outcome != "proved" and self.proof_lines:
            raise ValueError("only a proved attempt has a proof length")
        if self.outcome in ("not_stated", "not_tried") and (self.turns or self.spent_usd):
            raise ValueError("an attempt that did not run took no turns and cost nothing")
        return self


class StatementAttack(Contract):
    """What a cheap model made of a statement and of its negation. `statement_key` names the
    statement it was made of, so a later vet can tell the result still stands."""

    proof: ProofAttempt
    negation: ProofAttempt
    statement_key: str = Field(default="", max_length=64)

    @property
    def reading(self) -> Reading:
        if self.negation.outcome == "proved":
            return "negation_proved"
        if self.proof.outcome == "proved":
            return "proved"
        if "not_proved" in (self.proof.outcome, self.negation.outcome):
            return "neither"
        return "not_tried"

    @property
    def spent_usd(self) -> Decimal:
        return self.proof.spent_usd + self.negation.spent_usd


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
    attack: StatementAttack | None = None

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
    wrong: tuple[WrongTask, ...] = Field(default=(), max_length=MAX_TASKS)
    mutated: tuple[MutatedTask, ...] = Field(default=(), max_length=MAX_TASKS)
    omitted: tuple[Omitted, ...] = Field(default=(), max_length=MAX_TASKS)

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
        tried = [item.task for item in self.wrong]
        if len(set(tried)) != len(tried):
            raise ValueError("the record lists a task's wrong implementations twice")
        changed = [item.task for item in self.mutated]
        if len(set(changed)) != len(changed):
            raise ValueError("the record lists a task's mutations twice")
        return self


def vet(
    manifest: RunManifest,
    acceptance: AcceptanceManifest,
    acceptance_sha256: str,
    statements: tuple[VettedStatement, ...] = (),
    wrong: tuple[WrongTask, ...] = (),
    mutated: tuple[MutatedTask, ...] = (),
    omitted: tuple[Omitted, ...] = (),
) -> VettingRecord:
    """Trace each requirement to the checks that cover it, task by task, and keep `statements`,
    `wrong` and `mutated`."""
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
        wrong=wrong,
        mutated=mutated,
        omitted=omitted,
    )


def attack_flags(statement: VettedStatement) -> list[str]:
    attack = statement.attack
    if attack is None:
        return []
    who = f"task {statement.task}"
    found = []
    if attack.negation.outcome == "not_stated":
        found.append(f"{who}: could not state the negation, so it was not tried")
    if attack.reading == "negation_proved":
        found.append(
            f"{who}: a cheap model proved the negation in {attack.negation.turns} turns, "
            "so the statement is false as written"
        )
    elif attack.reading == "proved":
        found.append(
            f"{who}: a cheap model proved the statement in {attack.proof.turns} turns, "
            "so it may be trivial or vacuous"
        )
    return found


def _statement_flags(statement: VettedStatement) -> list[str]:
    found = attack_flags(statement)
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


def flags(record: VettingRecord, wrong: bool = True) -> list[str]:
    """The sentences that say what a trace found wanting, none when it is complete. The ones
    about wrong implementations and mutations are left out when `wrong` is false."""
    found: list[str] = []
    if record.requirements_listed:
        found += [f"requirement {item.id} has no check that covers it" for item in record.uncovered]
        found += [
            f"task {task.id}: check {check.id} covers no requirement"
            for task in record.tasks
            for check in task.untraced
        ]
    found += [line for item in record.statements for line in _statement_flags(item)]
    if not wrong:
        return found
    found += [line for item in record.wrong for line in wrong_flags(item)]
    found += [line for item in record.mutated for line in mutate_flags(item)]
    return found + [omitted_flags(item) for item in record.omitted]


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
    named = (
        {item.task for item in record.statements}
        | {item.task for item in record.wrong}
        | {item.task for item in record.mutated}
        | {item.task for item in record.omitted}
    )
    unknown = sorted(named - {t.id for t in manifest.tasks})
    if unknown:
        problems.append(f"{VETTING_FILE} names tasks the run lacks: {', '.join(unknown)}; {AGAIN}")
    if record.requirements_listed and sorted(task.id for task in record.tasks) != sorted(
        task.id for task in manifest.tasks
    ):
        problems.append(f"{VETTING_FILE} does not cover the tasks of the run; {AGAIN}")
    return problems
