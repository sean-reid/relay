"""What a person needs, beyond the bundle, to open one attempt of a run on their own machine."""

from pydantic import Field

from relay_domain.acceptance import AcceptanceManifest, CheckAdapter, CheckDefinition
from relay_domain.base import Contract
from relay_domain.identifiers import CommitId, Repository, RunId
from relay_domain.manifest import RunManifest, Task
from relay_domain.tasks import AttemptRecord, CheckRecord, KeptBundle

MAX_CHECKS = 200
HELD_OUT_ARGV = "held-out"


class OpenedAttempt(Contract):
    """An attempt, its task, the definitions of the task's checks, and the bundle that holds the
    attempt's commit, if one was kept.

    The record of a check that holds out files has no command and no log.

    A check that holds out files is reduced to what names it: its id, adapter, environment and
    the path it holds out, with no command, pattern or expectation. Held-out files themselves are
    never part of it.
    """

    run_id: RunId
    repository: Repository
    source_commit: CommitId
    task: Task
    attempt: AttemptRecord
    checks: tuple[CheckDefinition, ...] = Field(max_length=MAX_CHECKS)
    bundle: KeptBundle | None = None


def withheld(definition: CheckDefinition) -> CheckDefinition:
    """`definition` as a person who must not see the held-out files may see it. A command check
    keeps the one word its definition needs in place of its command."""
    if definition.held_out is None:
        return definition
    return CheckDefinition(
        argv=(HELD_OUT_ARGV,) if definition.adapter is CheckAdapter.COMMAND else (),
        id=definition.id,
        adapter=definition.adapter,
        version=definition.version,
        environment=definition.environment,
        timeout_seconds=definition.timeout_seconds,
        held_out=definition.held_out,
        proof_file=definition.proof_file,
    )


def _unseen(record: CheckRecord) -> CheckRecord:
    """A check's record without the command and the log of a check that holds out files."""
    if not record.held_out:
        return record
    return record.model_copy(update={"argv": (), "output": None, "output_sha256": None})


def opened(
    run_id: str,
    manifest: RunManifest,
    acceptance: AcceptanceManifest,
    attempt: AttemptRecord,
    bundle: KeptBundle | None,
) -> OpenedAttempt:
    """The attempt of a task of `manifest` with the task's checks as `withheld` shows them."""
    task = manifest.task(attempt.task_id)
    return OpenedAttempt(
        run_id=run_id,
        repository=manifest.source.repository,
        source_commit=manifest.source.commit,
        task=task,
        attempt=attempt.model_copy(
            update={"checks": tuple(_unseen(item) for item in attempt.checks)}
        ),
        checks=tuple(withheld(acceptance.check(name)) for name in task.acceptance_checks),
        bundle=bundle,
    )
