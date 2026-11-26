"""An optional owner-supplied scanner over the text a candidate adds, run on the host."""

import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path

from relay_controller.checks import LOCAL, run_check
from relay_controller.workspace import Workspace, _place
from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.identifiers import fold
from relay_domain.tasks import CheckRecord
from relay_store.gitio import GitError

SCAN_ID = "candidate-scan"
SUBJECT_FILE = "COMMIT_SUBJECT"
TIMEOUT_SECONDS = 60
OUTPUT_LIMIT = 4000


@dataclass(frozen=True)
class CandidateScan:
    """`command` is an argv prefix; the changed paths follow it."""

    command: tuple[str, ...]
    timeout_seconds: int = TIMEOUT_SECONDS


def parse_command(text: str | None) -> CandidateScan | None:
    """A scan from a command line split like a shell would, without ever running a shell."""
    words = shlex.split(text) if text else []
    return CandidateScan(tuple(words)) if words else None


def _argument(path: str) -> str:
    """A path that cannot be read as an option."""
    return f"./{path}" if path.startswith("-") else path


def _tail(log: Path) -> str:
    with log.open("rb") as handle:
        data = handle.read(OUTPUT_LIMIT + 1)
    shown = data[:OUTPUT_LIMIT].decode(errors="replace").strip()
    return shown + ("..." if len(data) > OUTPUT_LIMIT else "")


def scan_candidate(
    workspace: Workspace,
    scan: CandidateScan,
    base: str,
    candidate: str,
    run_directory: Path,
    evidence: str,
) -> CheckRecord:
    """Run the scanner on this machine, never in a container, over a directory holding only the lines `candidate` adds to `base`."""
    added = workspace.added_lines(base, candidate)
    if any(fold(path) == fold(SUBJECT_FILE) for path in added):
        return CheckRecord(
            check_id=SCAN_ID,
            version=1,
            adapter=CheckAdapter.COMMAND,
            outcome=CheckOutcome.FAILED,
            commit=candidate,
            argv=scan.command,
            detail=f"{SUBJECT_FILE} is a name the scan reserves for the commit subject",
        )
    definition = CheckDefinition(
        id=SCAN_ID,
        adapter=CheckAdapter.COMMAND,
        version=1,
        environment="host@1",
        argv=(*scan.command, *(_argument(path) for path in sorted(added))),
        timeout_seconds=scan.timeout_seconds,
    )
    with tempfile.TemporaryDirectory(prefix="relay-scan-") as name:
        tree = Path(name)
        try:
            for path, content in added.items():
                _place(tree, "100644", path, content)
            (tree / SUBJECT_FILE).write_text(workspace.subject(candidate) + "\n", "utf-8")
        except (OSError, ValueError) as error:
            raise GitError(f"cannot lay out the scan of {candidate}: {error}") from error
        record = run_check(definition, tree, candidate, run_directory, evidence, LOCAL)
    if record.outcome is not CheckOutcome.FAILED or record.output is None:
        return record
    output = _tail(run_directory / record.output)
    return record.model_copy(
        update={"detail": f"{record.detail}: {output}" if output else record.detail}
    )
