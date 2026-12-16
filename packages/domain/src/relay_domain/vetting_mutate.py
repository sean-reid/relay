"""What `relay-controller vet --mutate-reference` records: single edits a model proposed to a
reference solution that passes every check, and which of them the checks that count rejected."""

from typing import Annotated, Any, Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.identifiers import Slug
from relay_domain.money import Usd
from relay_domain.vetting_wrong import MAX_CHECKS, MAX_PATH_CHARS, CheckIds, Label, Line

MAX_MUTATIONS = 50
MUTATION_BYTES = 450
TASK_BYTES = 1500
TRIMMED_RULE_CHARS = 100
TRIMMED_PATCH_CHARS = 300
MAX_PATCH_CHARS = 3000
MAX_UNQUOTED = 20
Outcome = Literal["rejected", "survived", "did_not_build", "timed_out", "errored"]
Cut = Literal["none", "spend", "time", "count", "interrupted"]
CUT_WORDS = {
    "spend": "stopped at the spend cap",
    "time": "stopped at the time limit",
    "count": "stopped at the mutation limit",
    "interrupted": "was interrupted",
}
DROP_WORDS = (
    ("malformed", "not well formed"),
    ("out_of_scope", "in a file the task may not write"),
    ("not_found", "whose old text is not in the file"),
    ("ambiguous", "whose old text occurs more than once"),
    ("unchanged", "that change nothing"),
    ("unquoted", "whose rule is not in the brief or a context file"),
    ("repeated", "proposed twice"),
)


def task_bytes(mutations: int) -> int:
    """What the record of one task's mutations usually takes: a mutation with a short file name
    and a rule of a sentence is about 300 bytes, plus the room a survivor's patch takes once
    trimmed. A record over its cap is trimmed, then loses tasks."""
    return TASK_BYTES + (MUTATION_BYTES + 2 * TRIMMED_PATCH_CHARS) * mutations


class Omitted(Contract):
    """A code task whose mutations are not in the record, and why."""

    task: Slug
    reason: Line


class Dropped(Contract):
    """How many proposals were dropped before any ran, by the reason."""

    malformed: int = Field(default=0, ge=0)
    out_of_scope: int = Field(default=0, ge=0)
    not_found: int = Field(default=0, ge=0)
    ambiguous: int = Field(default=0, ge=0)
    unchanged: int = Field(default=0, ge=0)
    unquoted: int = Field(default=0, ge=0)
    repeated: int = Field(default=0, ge=0)

    @property
    def total(self) -> int:
        return sum(getattr(self, name) for name, _ in DROP_WORDS)


class Mutation(Contract):
    """One edit to the reference and what became of it. `rule` is the sentence of the brief or a
    context file it breaks. `rejected_by` is the first check that counts to fail it as a test;
    a survivor passed every check that counts. A survivor's change is `patch`, cut to
    `MAX_PATCH_CHARS` with `patch_cut` set when it was longer. `diff` names a file beside the
    handoff, which records written before the patch existed use instead."""

    label: Label
    file: Annotated[str, Field(min_length=1, max_length=MAX_PATH_CHARS)]
    rule: Line
    outcome: Outcome
    rejected_by: Slug | None = None
    diff: Annotated[str, Field(max_length=500)] | None = None
    patch: Annotated[str, Field(max_length=MAX_PATCH_CHARS)] | None = None
    patch_cut: bool = False
    detail: Line = ""

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if (self.outcome == "rejected") != (self.rejected_by is not None):
            raise ValueError(f"{self.label}: only a rejected mutation names the check that did")
        return self


class MutatedTask(Contract):
    """The mutations tried for one task. `key` names what the handoff contributed to them and
    `inputs` what the flags did, so a later vet can tell the result still stands; `reference` and
    `reference_sha256` name the directory they were made against and what it held. `counted` are the checks whose failure counts as a rejection;
    `ignored` are the checks that pass the reference and were left out, which a failed format or
    lint check would otherwise have joined. `proposed` is what the model returned, and `not_run`
    the valid ones a limit left unrun. `unquoted` holds the rules of up to `MAX_UNQUOTED` proposals
    dropped as not quoted, to show how they missed."""

    task: Slug
    key: str = Field(max_length=64)
    inputs: str = Field(max_length=64)
    reference: str = Field(default="", max_length=300)
    reference_sha256: str = Field(default="", max_length=64)
    model: str = Field(min_length=1, max_length=80)
    limit_usd: Usd
    spent_usd: Usd
    max_mutations: int = Field(ge=1, le=MAX_MUTATIONS)
    task_seconds: int = Field(ge=1)
    mutation_seconds: int = Field(ge=1)
    cut: Cut = "none"
    proposed: int = Field(ge=0)
    dropped: Dropped = Dropped()
    unquoted: tuple[Line, ...] = Field(default=(), max_length=MAX_UNQUOTED)
    not_run: int = Field(default=0, ge=0)
    counted: CheckIds = ()
    ignored: CheckIds = ()
    mutations: tuple[Mutation, ...] = Field(default=(), max_length=MAX_MUTATIONS)

    @model_validator(mode="after")
    def _agree(self) -> Self:
        labels = [item.label for item in self.mutations]
        if len(set(labels)) != len(labels):
            raise ValueError(f"task {self.task} lists a mutation twice")
        if self.proposed != self.dropped.total + len(self.mutations) + self.not_run:
            raise ValueError(f"task {self.task}: the proposals do not add up")
        if len(self.counted) + len(self.ignored) > MAX_CHECKS:
            raise ValueError(f"task {self.task} names too many checks")
        return self

    def count(self, outcome: Outcome) -> int:
        return sum(item.outcome == outcome for item in self.mutations)

    @property
    def survivors(self) -> tuple[Mutation, ...]:
        return tuple(item for item in self.mutations if item.outcome == "survived")


def _trimmed_mutation(item: Mutation) -> Mutation:
    update: dict[str, Any] = {"detail": "", "rule": item.rule[:TRIMMED_RULE_CHARS]}
    if item.patch is not None and len(item.patch) > TRIMMED_PATCH_CHARS:
        update |= {"patch": item.patch[:TRIMMED_PATCH_CHARS], "patch_cut": True}
    return item.model_copy(update=update)


def trimmed(found: MutatedTask) -> MutatedTask:
    """`found` with each mutation's detail cleared and its rule and patch cut, and the dropped
    quotes removed, to take less room."""
    shorter = tuple(_trimmed_mutation(item) for item in found.mutations)
    return found.model_copy(update={"mutations": shorter, "unquoted": ()})


def mutate_reading(found: MutatedTask) -> str:
    """The one line that says what the mutations of a task came to."""
    return (
        f"{len(found.mutations)} mutations run, {found.count('rejected')} rejected, "
        f"{found.count('survived')} survived, {found.count('did_not_build')} did not build, "
        f"{found.count('timed_out')} timed out"
        + (f", {found.count('errored')} errored" if found.count("errored") else "")
    )


def omitted_flags(found: Omitted) -> str:
    return f"task {found.task}: no mutations in the record: {found.reason}"


def mutate_flags(found: MutatedTask, base: str = "") -> list[str]:
    """The sentences that say what the mutations found wanting. A diff is named under `base`
    when one is given."""
    who = f"task {found.task}"
    lines = []
    if found.cut != "none":
        left = f", {found.not_run} proposed mutations were not run" if found.not_run else ""
        lines.append(
            f"{who}: the mutation pass {CUT_WORDS[found.cut]} after {len(found.mutations)} "
            f"mutations and ${found.spent_usd}{left}"
        )
    if found.dropped.total:
        why = ", ".join(
            f"{getattr(found.dropped, name)} {words}"
            for name, words in DROP_WORDS
            if getattr(found.dropped, name)
        )
        lines.append(f"{who}: {found.dropped.total} of {found.proposed} proposals dropped: {why}")
    lines += [
        f'{who}: {item.label} in {item.file} breaks "{item.rule}" and passes every check that '
        "counts" + _where(item, base)
        for item in found.survivors
    ]
    return lines


def _where(item: Mutation, base: str) -> str:
    if item.patch:
        return ", diff in the record" + (" (cut short)" if item.patch_cut else "")
    if item.diff:
        return f", diff at {base + '/' if base else ''}{item.diff}"
    return ", no diff was kept"
