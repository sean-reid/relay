"""What a person needs, beyond the bundle, to open one attempt of a run on their own machine."""

from collections.abc import Container, Iterable, Sequence

from pydantic import Field

from relay_domain.acceptance import (
    LEAN_ADAPTERS,
    RUNS_ARGV,
    AcceptanceManifest,
    CheckAdapter,
    CheckDefinition,
)
from relay_domain.base import Contract
from relay_domain.identifiers import CommitId, RelativeGlob, Repository, RunId, Slug
from relay_domain.manifest import RunManifest, Task
from relay_domain.tasks import AttemptRecord, CheckRecord, KeptBundle

MAX_CHECKS = 200
HELD_OUT_ARGV = "held-out"
HELD_OUT_DIGEST = "0" * 64
MAX_PATTERNS = 5000


class OpenedAttempt(Contract):
    """An attempt, its task, the definitions of the task's checks, and the bundle that holds the
    attempt's commit, if one was kept.

    A check that holds out files is reduced to what names it: its id, adapter, environment, the
    path it holds out and its protected paths, with a placeholder in place of its command and of
    the digest of its target. The record of a check in `no_logs` has no command, log or digest.
    `protected_paths` is every glob any check of the run protects, which decides whose fault a
    check's failure is. Held-out files themselves are never part of it.
    """

    run_id: RunId
    repository: Repository
    source_commit: CommitId
    task: Task
    attempt: AttemptRecord
    checks: tuple[CheckDefinition, ...] = Field(max_length=MAX_CHECKS)
    bundle: KeptBundle | None = None
    no_logs: tuple[Slug, ...] = Field(default=(), max_length=MAX_CHECKS)
    protected_paths: tuple[RelativeGlob, ...] = Field(default=(), max_length=MAX_PATTERNS)


def unlogged(checks: Iterable[CheckDefinition]) -> frozenset[str]:
    """The checks whose logs are never kept or shown: each that holds out files, and, when one is a
    held-out Lean challenge, every Lean check but the build, since the checks of a group share
    the verification log that reads the held-out statement."""
    found = list(checks)
    held = {item.id for item in found if item.held_out is not None}
    if any(item.adapter is CheckAdapter.LEAN_CHALLENGE for item in found if item.held_out):
        held |= {
            item.id
            for item in found
            if item.adapter in LEAN_ADAPTERS and item.adapter is not CheckAdapter.LEAN_BUILD
        }
    return frozenset(held)


def withheld(definition: CheckDefinition) -> CheckDefinition:
    """`definition` as a person who must not see the held-out files may see it. A command check
    keeps the one word its definition needs in place of its command, and the digest of a target is
    a placeholder, which a statement of few possible texts could be confirmed against."""
    if definition.held_out is None:
        return definition
    return CheckDefinition(
        argv=(HELD_OUT_ARGV,) if definition.adapter in RUNS_ARGV else (),
        expected_diff=HELD_OUT_ARGV if definition.adapter is CheckAdapter.SNAPSHOT else None,
        id=definition.id,
        adapter=definition.adapter,
        version=definition.version,
        environment=definition.environment,
        timeout_seconds=definition.timeout_seconds,
        held_out=definition.held_out,
        target=definition.target,
        target_sha256=None if definition.target_sha256 is None else HELD_OUT_DIGEST,
        protected_paths=definition.protected_paths,
        proof_file=definition.proof_file,
    )


def hides(record: CheckRecord, held_out: Container[str] | None) -> bool:
    """Whether a reader must not see what `record` says of a held-out file. The acceptance
    manifest says which checks to treat so, since a Lean record does not say it holds out files.
    With no manifest to ask, `held_out` is None and every record is treated so."""
    return held_out is None or record.held_out or record.check_id in held_out


def unseen(record: CheckRecord, held_out: Container[str] | None) -> CheckRecord:
    """A check's record, without the command, the log and the digests of what the check read
    when `hides` says so."""
    if not hides(record, held_out):
        return record
    return record.model_copy(
        update={
            "argv": (),
            "output": None,
            "output_sha256": None,
            "input_digest": None,
            "fingerprint": None,
        }
    )


def unseen_all(
    records: Sequence[CheckRecord], held_out: Container[str] | None
) -> tuple[CheckRecord, ...]:
    """`unseen` over records verified together. A Lean group has one input digest, which covers
    its held-out statement, so a record sharing it with a hidden one loses it too."""
    shared = {item.input_digest for item in records if hides(item, held_out)} - {None}
    cut = (unseen(item, held_out) for item in records)
    return tuple(
        item.model_copy(update={"input_digest": None}) if item.input_digest in shared else item
        for item in cut
    )


def opened(
    run_id: str,
    manifest: RunManifest,
    acceptance: AcceptanceManifest,
    attempt: AttemptRecord,
    bundle: KeptBundle | None,
) -> OpenedAttempt:
    """The attempt of a task of `manifest` with the task's checks as `withheld` shows them."""
    task = manifest.task(attempt.task_id)
    held = unlogged(acceptance.checks)
    return OpenedAttempt(
        run_id=run_id,
        repository=manifest.source.repository,
        source_commit=manifest.source.commit,
        task=task,
        attempt=attempt.model_copy(update={"checks": unseen_all(attempt.checks, held)}),
        checks=tuple(withheld(acceptance.check(name)) for name in task.acceptance_checks),
        bundle=bundle,
        no_logs=tuple(sorted(held)),
        protected_paths=tuple(
            dict.fromkeys(glob for item in acceptance.checks for glob in item.protected_paths)
        ),
    )
