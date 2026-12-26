"""A proof's Lean checks run on the pinned commit as the verifier runs them, and sorted by why
each one fails."""

import contextlib
import re
import time
from collections.abc import Sequence
from pathlib import Path

from relay_controller.check_result import is_sandbox_failure
from relay_controller.checks import CheckRunner
from relay_controller.held_out import HeldOutFiles
from relay_controller.lean_checks import LeanRunner
from relay_controller.lean_steps import AXIOM_NAMES, PHASE_LINE
from relay_controller.prove_classify import Kind, Verdict, clipped
from relay_controller.verify import checked
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.proof import TEXT_CHARS
from relay_domain.tasks import CheckRecord

NO_RUNNER = "the Lean image needs the container runner and Docker"
UNFAILED = "it did not fail as a check"
KERNEL_REJECTED = "kernel: rejected"
DISK_FULL = re.compile(r"no space left on device|enospc|could not write the log", re.IGNORECASE)
FILLED = "the build filled the disk or the log could not be written"
HEAD_BYTES = 1 << 20


def can_run(runner: CheckRunner) -> bool:
    return isinstance(runner, LeanRunner)


def _unfinished(record: CheckRecord) -> str:
    detail = record.detail or record.outcome.value
    if record.outcome is CheckOutcome.ENVIRONMENT_ERROR and "trusted" in detail:
        return f"{detail}; the trusted statement or its files are the problem"
    return detail


def _sorry_axioms(detail: str) -> bool:
    prefix = "axioms: "
    names = detail.removeprefix(prefix).split(", ") if detail.startswith(prefix) else []
    return "sorryAx" in names and set(names) <= AXIOM_NAMES


def candidate_began(records: Sequence[CheckRecord], logs: Path) -> bool:
    """Whether a log of the run holds the driver's marker that the candidate's code began to run.
    The driver prints it first and the log keeps its head, so the candidate cannot hide it."""
    for record in records:
        if record.output is None:
            continue
        with contextlib.suppress(OSError), (logs / record.output).open("rb") as handle:
            if PHASE_LINE.encode() in handle.read(HEAD_BYTES).splitlines():
                return True
    return False


def _filled(record: CheckRecord, began: bool) -> bool:
    """A sandbox failure that the candidate may have caused: it ran and the disk or log gave out."""
    return (
        began
        and record.outcome is CheckOutcome.ENVIRONMENT_ERROR
        and is_sandbox_failure(record.detail)
        and DISK_FULL.search(record.detail) is not None
    )


def _verdict(item: CheckDefinition, record: CheckRecord, verified: bool, began: bool) -> Verdict:
    """`verified` says every check of the proof has a result of its own, so a failure line came
    from the verify step and not from a build log the candidate wrote."""
    status, detail = record.exit_status, record.detail
    if record.outcome is CheckOutcome.PASSED:
        return Verdict(Kind.PASSES, status, "passed on the pinned commit")
    if _filled(record, began):
        return Verdict(Kind.WRONG_REASON, status, clipped(f"{FILLED}: {detail}"))
    if record.outcome is not CheckOutcome.FAILED:
        return Verdict(Kind.WRONG_REASON, status, clipped(_unfinished(record)))
    right = (item.adapter is CheckAdapter.LEAN_AXIOMS and _sorry_axioms(detail)) or (
        item.adapter is CheckAdapter.LEAN_RECHECK and detail == KERNEL_REJECTED
    )
    if right and verified:
        return Verdict(Kind.FAILS, status, clipped(detail))
    return Verdict(Kind.WRONG_REASON, status, clipped(f"{UNFAILED}: {detail}"))


def unrunnable(records: Sequence[CheckRecord], began: bool = False) -> str | None:
    """The sandbox line of the first check the host's sandbox failed, which a rerun may fix. A
    trusted file that is missing or unusable, a verifier that left no result or stopped on a
    status it does not know are the handoff's or the candidate's, and stay failures."""
    failed = [
        item.detail
        for item in records
        if item.outcome is CheckOutcome.ENVIRONMENT_ERROR
        and is_sandbox_failure(item.detail)
        and not _filled(item, began)
    ]
    return " ".join(failed[0].split()) if failed else None


def verified_run(definitions: Sequence[CheckDefinition], records: Sequence[CheckRecord]) -> bool:
    """Whether the verify step ran: the proof has a challenge check and every check has a result
    of its own, so a failure line is the verifier's and not the candidate's build log."""
    return any(item.adapter is CheckAdapter.LEAN_CHALLENGE for item in definitions) and all(
        item.outcome is not CheckOutcome.NOT_RUN for item in records
    )


def fit(head: str, detail: str, tail: str, limit: int = TEXT_CHARS) -> str:
    """`head`, `detail` and `tail` as one line of at most `limit` characters, cutting the front
    of `detail` and keeping its end."""
    room = limit - len(head) - len(tail)
    kept = detail if len(detail) <= room else "..." + detail[len(detail) - max(room - 3, 0) :]
    return head + kept + tail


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
    check; and the sandbox line when the host's sandbox failed a check, so nothing counts."""
    started = time.monotonic()
    records = checked(workspace, definitions, commit, name, logs, task, runner, held_out)
    seconds = time.monotonic() - started
    began = candidate_began(records, logs)
    why = unrunnable(records, began)
    if why is not None:
        return {}, why
    verified = verified_run(definitions, records)
    by_id = {record.check_id: record for record in records}
    found = {
        item.id: (_verdict(item, by_id[item.id], verified, began), seconds if at == 0 else 0.0)
        for at, item in enumerate(definitions)
    }
    return found, None
