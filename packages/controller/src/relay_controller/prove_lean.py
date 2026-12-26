"""A proof's Lean checks run on the pinned commit as the verifier runs them, and sorted by why
each one fails."""

import time
from collections.abc import Sequence
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.held_out import HeldOutFiles
from relay_controller.lean_checks import LeanRunner
from relay_controller.lean_steps import AXIOM_NAMES
from relay_controller.prove_classify import Kind, Verdict, clipped
from relay_controller.verify import checked
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord

NO_RUNNER = "the Lean image needs the container runner and Docker"
UNFAILED = "it did not fail as a check"
KERNEL_REJECTED = "kernel: rejected"


def can_run(runner: CheckRunner) -> bool:
    return isinstance(runner, LeanRunner)


def _sorry_axioms(detail: str) -> bool:
    prefix = "axioms: "
    names = detail.removeprefix(prefix).split(", ") if detail.startswith(prefix) else []
    return "sorryAx" in names and set(names) <= AXIOM_NAMES


def _verdict(item: CheckDefinition, record: CheckRecord, verified: bool) -> Verdict:
    """`verified` says every check of the proof has a result of its own, so a failure line came
    from the verify step and not from a build log the candidate wrote."""
    status, detail = record.exit_status, record.detail
    if record.outcome is CheckOutcome.PASSED:
        return Verdict(Kind.PASSES, status, "passed on the pinned commit")
    if record.outcome is not CheckOutcome.FAILED:
        return Verdict(Kind.WRONG_REASON, status, clipped(detail or record.outcome.value))
    right = (item.adapter is CheckAdapter.LEAN_AXIOMS and _sorry_axioms(detail)) or (
        item.adapter is CheckAdapter.LEAN_RECHECK and detail == KERNEL_REJECTED
    )
    if right and verified:
        return Verdict(Kind.FAILS, status, clipped(detail))
    return Verdict(Kind.WRONG_REASON, status, clipped(f"{UNFAILED}: {detail}"))


def unrunnable(records: Sequence[CheckRecord]) -> str | None:
    """Why the proof's checks could not be run, when the environment failed any of them: the
    sandbox line of the first, or what the verifier said."""
    failed = [item for item in records if item.outcome is CheckOutcome.ENVIRONMENT_ERROR]
    return clipped(failed[0].detail) if failed else None


def environment_reason(detail: str) -> str:
    return f"a check could not run because of the environment ({detail[:80]}); rerun prove"


def run_proof(
    workspace: Workspace,
    definitions: Sequence[CheckDefinition],
    commit: str,
    name: str,
    logs: Path,
    task: str,
    runner: CheckRunner,
    held_out: HeldOutFiles,
) -> tuple[dict[str, tuple[Verdict, float]], str | None]:
    """The verdict of each Lean check and the seconds the shared run took, charged to the first
    check; and why nothing counts when the environment failed a check."""
    started = time.monotonic()
    records = checked(workspace, definitions, commit, name, logs, task, runner, held_out)
    seconds = time.monotonic() - started
    why = unrunnable(records)
    if why is not None:
        return {}, environment_reason(why)
    verified = all(item.outcome is not CheckOutcome.NOT_RUN for item in records)
    by_id = {record.check_id: record for record in records}
    found = {
        item.id: (_verdict(item, by_id[item.id], verified), seconds if at == 0 else 0.0)
        for at, item in enumerate(definitions)
    }
    return found, None
