"""An optional owner-supplied scanner over the text a candidate adds, run on the host."""

import os
import re
import shlex
import tempfile
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_controller.check_result import timed_out_line
from relay_controller.checks import LOCAL, run_check
from relay_controller.sentences import scan_timed_out
from relay_controller.workspace import TooLargeError, Workspace, _place
from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.identifiers import fold
from relay_domain.tasks import CheckRecord
from relay_store.gitio import GitError

SCAN_ID = "candidate-scan"
SUBJECT_FILE = "COMMIT_SUBJECT"
TIMEOUT_SECONDS = 60
OUTPUT_LIMIT = 4000
MAX_FILES = 2000
MAX_BYTES = 5_000_000
MAX_STREAM_BYTES = 4 * MAX_BYTES + (1 << 20)
MAX_ARGV_BYTES = 100_000
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
DROPPED = {"Cc", "Cf", "Zl", "Zp"}


@dataclass(frozen=True)
class CandidateScan:
    """`command` is an argv prefix; COMMIT_SUBJECT and the changed paths follow it."""

    command: tuple[str, ...]
    timeout_seconds: int = TIMEOUT_SECONDS
    max_files: int = MAX_FILES
    max_bytes: int = MAX_BYTES
    max_stream_bytes: int = MAX_STREAM_BYTES
    max_argv_bytes: int = MAX_ARGV_BYTES


def parse_command(text: str | None) -> CandidateScan | None:
    """A scan from a command line split like a shell would, without ever running a shell."""
    words = shlex.split(text) if text else []
    return CandidateScan(tuple(words)) if words else None


def _argument(path: str) -> str:
    """A path that cannot be read as an option."""
    return f"./{path}" if path.startswith("-") else path


def printable(text: str) -> str:
    """Printable ASCII, with an escape for everything else, for text a candidate controls."""
    return text.encode("unicode_escape").decode("ascii")


def _clean(data: bytes) -> str:
    text = ANSI.sub("", data.decode(errors="replace"))
    kept = (c for c in text if c in "\n\t" or unicodedata.category(c) not in DROPPED)
    return "".join(kept).strip()


def _tail(log: Path) -> str:
    with log.open("rb") as handle:
        data = handle.read(OUTPUT_LIMIT * 4 + 1)
    shown = _clean(data)
    return shown[:OUTPUT_LIMIT] + (
        "..." if len(shown) > OUTPUT_LIMIT or len(data) > OUTPUT_LIMIT * 4 else ""
    )


def _folded(path: str) -> str:
    return "/".join(fold(part) for part in path.split("/"))


def _collision(paths: Sequence[str]) -> str | None:
    """Two added paths, or one and the subject file, that would share a place in the scan."""
    subject = fold(SUBJECT_FILE)
    seen: dict[str, str] = {}
    for path in sorted(paths):
        if any(fold(part) == subject for part in path.split("/")):
            return (
                f"{printable(path)} collides with {SUBJECT_FILE}, "
                "the file holding the commit subject"
            )
        key = _folded(path)
        if key in seen:
            return (
                f"{printable(seen[key])} and {printable(path)} would be the same file in the scan"
            )
        seen[key] = path
    for key, path in seen.items():
        for other, name in seen.items():
            if other.startswith(key + "/"):
                return (
                    f"{printable(path)} and {printable(name)} "
                    "would be a file and a directory in the scan"
                )
    return None


def _refused(candidate: str, scan: CandidateScan, detail: str) -> CheckRecord:
    return CheckRecord(
        check_id=SCAN_ID,
        version=1,
        adapter=CheckAdapter.COMMAND,
        outcome=CheckOutcome.FAILED,
        commit=candidate,
        argv=scan.command,
        detail=detail,
    )


def _too_large(scan: CandidateScan) -> str:
    return (
        "this change is too large to scan; make a smaller one. The scan handles "
        f"{scan.max_files} files, {scan.max_bytes} bytes of added text, "
        f"{scan.max_stream_bytes} bytes of added and removed text together, "
        f"and {scan.max_argv_bytes} bytes of path names"
    )


def scan_candidate(
    workspace: Workspace,
    scan: CandidateScan,
    base: str,
    candidate: str,
    run_directory: Path,
    evidence: str,
) -> CheckRecord:
    """Run the scanner on this machine, never in a container, over what `candidate` adds to `base`.

    It runs in a directory holding the added lines of each file and COMMIT_SUBJECT, and gets
    COMMIT_SUBJECT first and the changed paths after.
    """
    try:
        added = workspace.added_lines(
            base,
            candidate,
            max_files=scan.max_files,
            max_bytes=scan.max_bytes,
            max_stream=scan.max_stream_bytes,
        )
    except TooLargeError:
        return _refused(candidate, scan, _too_large(scan))
    names = sorted(added)
    if sum(len(os.fsencode(_argument(path))) + 1 for path in names) > scan.max_argv_bytes:
        return _refused(candidate, scan, _too_large(scan))
    problem = _collision(names)
    if problem:
        return _refused(candidate, scan, problem)
    definition = CheckDefinition(
        id=SCAN_ID,
        adapter=CheckAdapter.COMMAND,
        version=1,
        environment="host@1",
        argv=(*scan.command, SUBJECT_FILE, *(_argument(path) for path in names)),
        timeout_seconds=scan.timeout_seconds,
    )
    with tempfile.TemporaryDirectory(prefix="relay-scan-") as name:
        tree = Path(name)
        for path, content in added.items():
            try:
                _place(tree, "100644", path, content)
            except (OSError, ValueError) as error:
                reason = getattr(error, "strerror", None) or "not a path a tree may hold"
                return _refused(
                    candidate, scan, f"{printable(path)} cannot be laid out for the scan: {reason}"
                )
        try:
            (tree / SUBJECT_FILE).write_text(workspace.subject(candidate) + "\n", "utf-8")
        except OSError as error:
            raise GitError(f"cannot lay out the scan of {candidate}: {error}") from error
        record = run_check(
            definition, tree, candidate, run_directory, evidence, LOCAL, candidate_signals=False
        )
    record = record.model_copy(update={"argv": (*scan.command, f"<{len(names)} paths>")})
    if record.detail == timed_out_line(definition.id, definition.timeout_seconds):
        detail = scan_timed_out(record.detail)
        record = record.model_copy(update={"detail": detail})
    if record.outcome is not CheckOutcome.FAILED or record.output is None:
        return record
    output = _tail(run_directory / record.output)
    return record.model_copy(
        update={"detail": f"{record.detail}: {output}" if output else record.detail}
    )
