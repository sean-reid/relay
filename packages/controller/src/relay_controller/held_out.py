"""Each check's own copy of the export, the held-out files laid over it, and the feedback they may give."""

import contextlib
import json
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from relay_controller.check_result import Fault, held_out_sandbox_line, held_out_setup_line
from relay_controller.held_out_names import Declared
from relay_controller.sandbox_tree import open_up
from relay_domain.acceptance import AcceptanceManifest, CheckOutcome
from relay_domain.bundle import BundleIndex
from relay_domain.held_out import landings, overlaps
from relay_domain.identifiers import fold

HeldOutFiles = Mapping[str, Mapping[str, Path]]

MAX_SCANNED_BYTES = 1 << 20
MAX_LINE_CHARS = 4096
MAX_MATCHES = 20
MAX_MATCH_CHARS = 200
MATCH_TIMEOUT_SECONDS = 5

_MATCHER = """
import json, re, sys
pattern, lines, shown, width = json.loads(sys.stdin.read())
found = {}
for line in lines:
    for match in re.finditer(pattern, line):
        if match.group(0):
            found.setdefault(match.group(0)[:width], None)
names = list(found)
json.dump([names[:shown], max(len(names) - shown, 0)], sys.stdout)
"""

_NAMER = """
import json, re, sys
pattern, lines, tiers, shown = json.loads(sys.stdin.read())
def word(char):
    return char.isalnum() or char == "_"
prepared = []
for tier in tiers:
    table = {}
    for text, index in tier:
        if text:
            table.setdefault(len(text), {}).setdefault(text, index)
    prepared.append((sorted(table, reverse=True), table, {text[0] for text, _ in tier if text}))
def find(match):
    for sizes, table, firsts in prepared:
        for at, char in enumerate(match):
            if char not in firsts or (at and word(char) and word(match[at - 1])):
                continue
            for size in sizes:
                end = at + size
                head = match[at:end]
                if head in table[size] and not (end < len(match) and word(head[-1]) and word(match[end])):
                    return table[size][head]
    return None
found = {}
for line in lines:
    for match in re.finditer(pattern, line):
        if match.group(0):
            index = find(match.group(0))
            if index is not None:
                found.setdefault(index, None)
order = list(found)
json.dump([order[:shown], max(len(order) - shown, 0)], sys.stdout)
"""


class OverlayError(Exception):
    pass


def collect(
    acceptance: AcceptanceManifest, index: BundleIndex, resolve: Callable[[str], Path]
) -> dict[str, dict[str, Path]]:
    """For each held-out check, the stored file behind every path it lands in a tree."""
    return {
        check.id: {
            landing: resolve(entry.path) for landing, entry in landings(check, index.files).items()
        }
        for check in acceptance.checks
        if check.held_out
    }


def held_paths(files: HeldOutFiles, path: str) -> list[str]:
    """The checks that hold out `path`, or something under it or above it."""
    return [
        check_id
        for check_id, landed in files.items()
        if any(overlaps(path, landing) for landing in landed)
    ]


def _lay(tree: Path, files: Mapping[str, Path]) -> None:
    for landing, source in sorted(files.items()):
        parent = tree
        for part in Path(landing).parent.parts:
            parent = parent / part
            try:
                mode = parent.lstat().st_mode
            except FileNotFoundError:
                parent.mkdir()
                continue
            if not stat.S_ISDIR(mode):
                raise OverlayError(f"{parent.relative_to(tree)} is not a plain directory")
        target = parent / Path(landing).name
        if target.exists() or target.is_symlink():
            raise OverlayError(f"{landing} already exists in the tree")
        shutil.copyfile(source, target)
        target.chmod(0o644)


@contextlib.contextmanager
def _scratch_copy(tree: Path, files: Mapping[str, Path]) -> Iterator[Path]:
    copy: Path | None = None
    try:
        try:
            # Beside the tree and no longer than its name, so no path fits in the tree but not here.
            copy = Path(tempfile.mkdtemp(prefix=tree.name[:-8], dir=tree.parent))
            shutil.copytree(tree, copy, symlinks=True, dirs_exist_ok=True)
            _lay(copy, files)
        except OSError as error:
            raise OverlayError(error.strerror or str(error)) from error
        yield copy
    except BaseException:
        if copy is not None and not _discard(copy):
            print(f"relay: could not remove {copy}", file=sys.stderr)
        raise
    if not _discard(copy):
        raise OverlayError("the overlay copy could not be removed")


def laid_over(tree: Path, files: Mapping[str, Path]) -> AbstractContextManager[Path]:
    """A copy of `tree` with `files` laid over it, removed on exit; `tree` is not changed."""
    return _scratch_copy(tree, files)


def copied(tree: Path) -> AbstractContextManager[Path]:
    """A copy of `tree`, removed on exit; `tree` is not changed."""
    return _scratch_copy(tree, {})


def _discard(scratch: Path) -> bool:
    """Remove the copy, opening up modes the check left if it must; whether it is gone."""
    shutil.rmtree(scratch, ignore_errors=True)
    if scratch.exists():
        with contextlib.suppress(OSError):
            open_up(scratch)
        shutil.rmtree(scratch, ignore_errors=True)
    return not scratch.exists()


def read_scanned(log: Path) -> bytes:
    """The part of a check log that feedback matching reads, never more than the cap."""
    with log.open("rb") as handle:
        return handle.read(MAX_SCANNED_BYTES)


def _ask(script: str, request: list[object]) -> Any:
    """The JSON a child process running `script` answers `request` with, or None when it gave
    none: it ran past the deadline or failed."""
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-c", script],
            input=json.dumps(request).encode(),
            capture_output=True,
            timeout=MATCH_TIMEOUT_SECONDS,
            check=False,
        )
        if done.returncode != 0:
            return None
        return json.loads(done.stdout)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def _log_lines(output: bytes) -> list[str]:
    return [
        line[:MAX_LINE_CHARS]
        for line in output[:MAX_SCANNED_BYTES].decode(errors="replace").splitlines()
    ]


def try_matches(pattern: str, output: bytes) -> tuple[list[str], int] | None:
    """Each distinct match of `pattern`, whole, within the first MiB of output, line by line.

    The matcher runs in a child process with a deadline. None means it gave no answer: the
    pattern backtracked past the deadline or the child failed.
    """
    if not output:
        return [], 0
    answer = _ask(_MATCHER, [pattern, _log_lines(output), MAX_MATCHES, MAX_MATCH_CHARS])
    if not isinstance(answer, list):
        return None
    try:
        shown, left = answer
        return [str(item) for item in shown], int(left)
    except (TypeError, ValueError):
        return None


def named_matches(pattern: str, output: bytes, declared: Declared) -> tuple[list[str], int]:
    """The declared names that a match of `pattern` in the first MiB of output contains whole, in
    log order and each once, as the controller writes them, and how many more there are past the
    limit. No answer is no names. Nothing the process printed is returned."""
    if not output:
        return [], 0
    answer = _ask(
        _NAMER, [pattern, _log_lines(output), [list(tier) for tier in declared.tiers], MAX_MATCHES]
    )
    try:
        indexes, left = answer
        return [f"failed: {declared.shown[int(at)]}" for at in indexes], int(left)
    except (TypeError, ValueError, IndexError):
        return [], 0


def matches(pattern: str, output: bytes) -> tuple[list[str], int]:
    """`try_matches`, where no answer is no matches, so a runaway pattern cannot stop verification."""
    return try_matches(pattern, output) or ([], 0)


def unavailable(check_id: str, outcome: CheckOutcome, fault: Fault | None) -> str:
    """What the worker may be told of a held-out check that gave no pass or fail: a fixed line."""
    if fault is Fault.SANDBOX:
        return held_out_sandbox_line(check_id)
    if fault is Fault.SETUP:
        return held_out_setup_line(check_id)
    if fault is Fault.TIMED_OUT:
        return f"held-out check {check_id} timed out"
    if outcome is CheckOutcome.INCONCLUSIVE:
        return f"held-out check {check_id} gave no verdict"
    return f"held-out check {check_id} could not be run"


def limited_feedback(
    check_id: str, pattern: str | None, output: bytes, declared: Declared | None = None
) -> str:
    """What the worker may be told about a failed held-out check: that it failed, and the
    matches of its feedback pattern, never the output. With `declared`, the matches are only the
    declared names the pattern's matches contain."""
    lines = [f"held-out check {check_id} failed"]
    if pattern is not None:
        shown, left = (
            matches(pattern, output)
            if declared is None
            else named_matches(pattern, output, declared)
        )
        lines += shown
        if left:
            lines.append(f"and {left} more not shown")
    return "\n".join(lines)


def source_conflicts(files: HeldOutFiles, paths: Sequence[str]) -> list[str]:
    """Landing paths that exist in a source tree, or sit under a file in it."""
    taken = {fold(path) for path in paths}
    directories = {
        fold("/".join(parts[:count]))
        for parts in (path.split("/") for path in paths)
        for count in range(1, len(parts))
    }
    occupied = taken | directories
    found: list[str] = []
    for check_id, landed in files.items():
        for landing in landed:
            parts = landing.split("/")
            if fold(landing) in occupied:
                found.append(
                    f"held-out check {check_id} lands a file at {landing}, which the source has"
                )
            elif any(fold("/".join(parts[:count])) in taken for count in range(1, len(parts))):
                found.append(
                    f"held-out check {check_id} lands {landing} under a file the source has"
                )
    return found
