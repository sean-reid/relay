"""A proof's Lean checks run on the pinned commit as the verifier runs them, and sorted by why
each one fails."""

import time
from collections.abc import Sequence
from pathlib import Path

from relay_controller.check_result import is_sandbox_failure
from relay_controller.checks import CheckRunner
from relay_controller.held_out import HeldOutFiles
from relay_controller.lean_checks import LeanRunner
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


def _verdict(item: CheckDefinition, record: CheckRecord) -> Verdict:
    status, detail = record.exit_status, record.detail
    if record.outcome is CheckOutcome.PASSED:
        return Verdict(Kind.PASSES, status, "passed on the pinned commit")
    if record.outcome is not CheckOutcome.FAILED:
        return Verdict(
            Kind.WRONG_REASON,
            status,
            clipped(detail or record.outcome.value),
            environment=record.outcome is CheckOutcome.ENVIRONMENT_ERROR,
        )
    lines = detail.splitlines()
    if item.adapter is CheckAdapter.LEAN_AXIOMS and any(
        line.startswith("axioms:") and "sorryAx" in line for line in lines
    ):
        return Verdict(Kind.FAILS, status, clipped(detail))
    if item.adapter is CheckAdapter.LEAN_RECHECK and KERNEL_REJECTED in lines:
        return Verdict(Kind.FAILS, status, clipped(detail))
    return Verdict(Kind.WRONG_REASON, status, clipped(f"{UNFAILED}: {detail}"))


def unrunnable(records: Sequence[CheckRecord]) -> str | None:
    """Why the proof's checks could not be run at all, when the sandbox failed every one."""
    failed = [
        item
        for item in records
        if item.outcome is CheckOutcome.ENVIRONMENT_ERROR and is_sandbox_failure(item.detail)
    ]
    return clipped(failed[0].detail) if failed and len(failed) == len(records) else None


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
    check; and why nothing ran when the sandbox failed every check."""
    started = time.monotonic()
    records = checked(workspace, definitions, commit, name, logs, task, runner, held_out)
    seconds = time.monotonic() - started
    why = unrunnable(records)
    if why is not None:
        return {}, why
    by_id = {record.check_id: record for record in records}
    found = {
        item.id: (_verdict(item, by_id[item.id]), seconds if at == 0 else 0.0)
        for at, item in enumerate(definitions)
    }
    return found, None
