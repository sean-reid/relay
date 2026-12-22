"""Each check's own copy of the export, the held-out files laid over it, and the feedback they may give."""

import contextlib
import errno
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from relay_controller import copy_room
from relay_controller.check_result import (
    Fault,
    held_out_handoff_line,
    held_out_sandbox_line,
    held_out_setup_line,
)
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
MAX_FEEDBACK_LINES = 20
MAX_UNNAMED = 20
MAX_FEEDBACK_LINE_CHARS = 200
MAX_MATCH_CHARS = MAX_FEEDBACK_LINE_CHARS
FAILED_PREFIX = "failed: "
PARTLY_READ = "the log was only partly read"
NO_NAME = "no test name could be read"
MIN_HELD_LINE = 5
NAME_BUDGET_SECONDS = 3.0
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
import json, re, sys, time
pattern, lines, tiers, cap, budget = json.loads(sys.stdin.read())
deadline = time.monotonic() + budget
class Spent(Exception):
    pass
GAP = 200
def tick():
    if time.monotonic() > deadline:
        raise Spent
def word(char):
    return char.isalnum() or char == "_"
def compatible(left, right):
    left, right = re.sub(r":[0-9]+(?::[0-9]+)?$", "", left.removeprefix("./")), right.removeprefix("./")
    return left == right or left.endswith("/" + right) or right.endswith("/" + left)
prepared = []
for separator, literals, templates, forbidden in tiers:
    table = {}
    for text, index, groups in literals:
        if text:
            table.setdefault(len(text), {}).setdefault(text, (index, groups))
    firsts = {text[0] for text, _, _ in literals if text}
    prepared.append((separator, forbidden, sorted(table, reverse=True), table, firsts, templates))
def names_no_other_file(line, at, separator, groups):
    before = line[:at]
    if not separator or not groups or not before.endswith(separator):
        return True
    words = before[: -len(separator)].split()
    token = words[-1] if words else ""
    if separator in token or not ("/" in token or "." in token):
        return False
    return any(compatible(token, group) for group in groups)
def template_at(line, template, start, end):
    parts, _, lead, trail, _ = template
    first = parts[0]
    at = line.find(first)
    while at != -1 and at < end:
        tick()
        if lead or not (at and word(first[0]) and word(line[at - 1])):
            last = at + len(first)
            for part in parts[1:]:
                found = line.find(part, last, last + GAP + len(part))
                if found < 0:
                    last = -1
                    break
                last = found + len(part)
            if last > start and (
                trail or not (last < len(line) and word(parts[-1][-1]) and word(line[last]))
            ):
                return at
        at = line.find(first, at + 1)
    return None
def find(line, start, end):
    for separator, forbidden, sizes, table, firsts, templates in prepared:
        if sizes:
            for at in range(max(0, start - sizes[0] + 1), min(end, len(line))):
                if at % 64 == 0:
                    tick()
                char = line[at]
                if char not in firsts or (at and word(char) and word(line[at - 1])):
                    continue
                if forbidden and line[:at].endswith(forbidden):
                    continue
                for size in sizes:
                    stop = at + size
                    hit = table[size].get(line[at:stop]) if stop > start else None
                    if hit is None or (stop < len(line) and word(line[stop - 1]) and word(line[stop])):
                        continue
                    if names_no_other_file(line, at, separator, hit[1]):
                        return hit[0]
        for template in templates:
            at = template_at(line, template, start, end)
            if at is not None and names_no_other_file(line, at, separator, template[4]):
                return template[1]
    return None
found = set()
unnamed = set()
seen = {}
partial = False
try:
    for line in lines:
        for match in re.finditer(pattern, line):
            if not match.group(0):
                continue
            tick()
            key = (line, match.start(), match.end())
            if key not in seen:
                seen[key] = find(line, match.start(), match.end()) if len(seen) < 20000 else None
            index = seen[key]
            if index is not None:
                found.add(index)
            elif len(unnamed) <= cap:
                unnamed.add(match.group(0))
except Spent:
    partial = True
json.dump([sorted(found), min(len(unnamed), cap + 1), partial], sys.stdout)
"""


class OverlayError(Exception):
    pass


OUT_OF_ROOM = (errno.ENOSPC, errno.EDQUOT)


def _free_after(directory: Path) -> int | None:
    try:
        return copy_room.free(directory)
    except OSError:
        return None


def _ran_out(directory: Path, size: copy_room.Size) -> str:
    try:
        return copy_room.ran_out(directory, copy_room.free(directory), copy_room.needed(size))
    except OSError:
        return f"the copy ran out of room in {directory}"


class ShortOfRoomError(OverlayError):
    """The directory the copy lands in has less room than the copy needs: the machine's fault."""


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
def _scratch_copy(
    tree: Path,
    files: Mapping[str, Path],
    report: Callable[[copy_room.Took], None] | None = None,
) -> Iterator[Path]:
    copy: Path | None = None
    directory = tree.parent
    size: copy_room.Size | None = None
    full: list[OSError] = []

    def copy_file(source: Any, target: Any, **options: Any) -> Any:
        try:
            return shutil.copy2(source, target, **options)
        except OSError as error:
            if error.errno in OUT_OF_ROOM:
                full.append(error)
            raise

    try:
        try:
            size = copy_room.measure(tree)
            before = copy_room.free(directory)
            wanted = copy_room.needed(size)
            if before < wanted:
                raise ShortOfRoomError(copy_room.shortage(directory, before, wanted))
            # Beside the tree and no longer than its name, so no path fits in the tree but not here.
            copy = Path(tempfile.mkdtemp(prefix=tree.name[:-8], dir=directory))
            started = time.monotonic()
            shutil.copytree(tree, copy, symlinks=True, dirs_exist_ok=True, copy_function=copy_file)
            seconds = time.monotonic() - started
            _lay(copy, files)
            if report is not None:
                report(copy_room.Took(size, seconds, before, _free_after(directory), directory))
        except OSError as error:
            if (error.errno in OUT_OF_ROOM or full) and size is not None:
                raise ShortOfRoomError(_ran_out(directory, size)) from error
            raise OverlayError(error.strerror or str(error)) from error
        yield copy
    except BaseException:
        if copy is not None and not _discard(copy):
            print(f"relay: could not remove {copy}", file=sys.stderr)
        raise
    if not _discard(copy):
        raise OverlayError("the overlay copy could not be removed")


def laid_over(
    tree: Path,
    files: Mapping[str, Path],
    report: Callable[[copy_room.Took], None] | None = None,
) -> AbstractContextManager[Path]:
    """A copy of `tree` with `files` laid over it, removed on exit; `tree` is not changed.
    `report` is given the copy's size, time and free bytes once it is made."""
    return _scratch_copy(tree, files, report)


def copied(
    tree: Path, report: Callable[[copy_room.Took], None] | None = None
) -> AbstractContextManager[Path]:
    """A copy of `tree`, removed on exit; `tree` is not changed."""
    return _scratch_copy(tree, {}, report)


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


def named_lines(pattern: str, output: bytes, declared: Declared) -> list[str]:
    """The lines that tell the worker which declared names a match of `pattern` in the first MiB
    of output holds as whole names, in the order the held-out files declare them, how many
    matches are tied to none, and whether the search ran out of time. Nothing the process
    printed is returned, and the lines fit one prompt entry. No answer is no lines."""
    if not output:
        return []
    answer = _ask(
        _NAMER,
        [
            pattern,
            _log_lines(output),
            [list(tier) for tier in declared.tiers],
            MAX_UNNAMED,
            NAME_BUDGET_SECONDS,
        ],
    )
    try:
        indexes, unnamed, partial = answer
        names = [clipped(f"{FAILED_PREFIX}{declared.shown[int(at)]}") for at in indexes]
        unnamed = int(unnamed)
    except (TypeError, ValueError, IndexError):
        return []
    tail = []
    if unnamed > MAX_UNNAMED:
        tail.append(f"and more than {MAX_UNNAMED} other matches not tied to a test name")
    elif unnamed:
        plural = "matches" if unnamed > 1 else "match"
        tail.append(f"and {unnamed} other {plural} not tied to a test name")
    if partial:
        tail.append(PARTLY_READ)
    room = MAX_FEEDBACK_LINES - 1 - len(tail)
    more = len(names) - room if len(names) > room else 0
    if more:
        names = names[: room - 1]
        more += 1
    return names + ([f"and {more} more not shown"] if more else []) + tail


def clipped(line: str) -> str:
    return line[:MAX_FEEDBACK_LINE_CHARS]


def unavailable(check_id: str, outcome: CheckOutcome, fault: Fault | None) -> str:
    """What the worker may be told of a held-out check that gave no pass or fail: a fixed line."""
    if fault is Fault.SANDBOX:
        return held_out_sandbox_line(check_id)
    if fault is Fault.SETUP:
        return held_out_setup_line(check_id)
    if fault is Fault.HANDOFF:
        return held_out_handoff_line(check_id)
    if fault is Fault.TIMED_OUT:
        return f"held-out check {check_id} timed out"
    if outcome is CheckOutcome.INCONCLUSIVE:
        return f"held-out check {check_id} gave no verdict"
    return f"held-out check {check_id} could not be run"


def held_lines(files: Mapping[str, Path]) -> frozenset[str]:
    """The stripped lines of the held-out files, longer than MIN_HELD_LINE, read up to a cap."""
    found: set[str] = set()
    for stored in files.values():
        try:
            with stored.open("rb") as handle:
                text = handle.read(MAX_SCANNED_BYTES).decode("utf-8", errors="replace")
        except OSError:
            continue
        found.update(
            line for line in map(str.strip, text.splitlines()) if len(line) > MIN_HELD_LINE
        )
    return frozenset(found)


def limited_feedback(
    check_id: str,
    pattern: str | None,
    output: bytes,
    declared: Declared | None = None,
    held: frozenset[str] = frozenset(),
) -> str:
    """What the worker may be told about a failed held-out check: that it failed, and the
    declared names the pattern's matches contain. When no declared name can be read it is told
    that, and nothing the process printed. A line that holds a line of a held-out file is dropped."""
    lines = [f"held-out check {check_id} failed"]
    if pattern is not None:
        if declared is not None:
            lines += named_lines(pattern, output, declared)
        else:
            lines.append(NO_NAME)
    kept = [
        line
        for line in lines[1:]
        if not line.startswith(FAILED_PREFIX) or not any(text in line for text in held)
    ]
    return "\n".join(lines[:1] + kept)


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
