"""The expected change of a snapshot check: a unified diff over the base output, applied exactly."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

STDOUT = "stdout"
ABSENT = b"/dev/null"
HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@")
PREAMBLE = (
    b"diff ",
    b"index ",
    b"new file mode",
    b"deleted file mode",
    b"old mode",
    b"new mode",
    b"similarity index",
    b"rename ",
)
Outputs = Mapping[str, bytes | None]


class SnapshotDiffError(ValueError):
    """The expected diff is malformed, names an output the check does not have, or does not
    apply to the base output."""


@dataclass(frozen=True)
class Hunk:
    start: int
    old: tuple[bytes, ...]
    new: tuple[bytes, ...]


@dataclass(frozen=True)
class Section:
    creates: bool
    deletes: bool
    hunks: tuple[Hunk, ...]


def lines_of(data: bytes | None) -> list[bytes]:
    """The lines of an output, each without its newline. A missing final newline is the one
    difference that is not held against an output."""
    if not data:
        return []
    parts = data.split(b"\n")
    return parts[:-1] if parts[-1] == b"" else parts


def normalized(data: bytes | None) -> bytes | None:
    """`data` with its final newline supplied when it lacks one; absent stays absent."""
    if data is None:
        return None
    return b"".join(line + b"\n" for line in lines_of(data))


def _name(raw: bytes, names: Sequence[str]) -> bytes:
    """The output a header path stands for: the path as written or with a one-letter `a/`, `b/`
    prefix removed, and without a timestamp after a tab."""
    path = raw.split(b"\t")[0].rstrip()
    if path == ABSENT:
        return path
    known = {name.encode() for name in names}
    if path in known:
        return path
    if path[:2] in (b"a/", b"b/") and path[2:] in known:
        return path[2:]
    raise SnapshotDiffError(
        f"the expected diff names {path.decode(errors='replace')}, which is neither stdout "
        "nor a snapshot file of the check"
    )


def _hunk(rows: list[bytes], at: int, section: str) -> tuple[Hunk, int]:
    found = HUNK.match(rows[at])
    if found is None:
        raise SnapshotDiffError(f"line {at + 1} of the expected diff is not a hunk header")
    start = int(found.group(1))
    wanted_old = 1 if found.group(2) is None else int(found.group(2))
    wanted_new = 1 if found.group(3) is None else int(found.group(3))
    old: list[bytes] = []
    new: list[bytes] = []
    at += 1
    while len(old) < wanted_old or len(new) < wanted_new:
        if at >= len(rows):
            raise SnapshotDiffError(f"a hunk of {section} in the expected diff ends early")
        row = rows[at]
        mark, text = row[:1], row[1:]
        if mark == b"\\":
            at += 1
            continue
        if mark in (b" ", b""):
            old.append(text)
            new.append(text)
        elif mark == b"-":
            old.append(text)
        elif mark == b"+":
            new.append(text)
        else:
            raise SnapshotDiffError(f"line {at + 1} of the expected diff is not part of a hunk")
        if len(old) > wanted_old or len(new) > wanted_new:
            raise SnapshotDiffError(
                f"a hunk of {section} in the expected diff has the wrong counts"
            )
        at += 1
    while at < len(rows) and rows[at].startswith(b"\\"):
        at += 1
    return Hunk(start, tuple(old), tuple(new)), at


def parse(diff: bytes, names: Sequence[str]) -> dict[str, Section]:
    """The sections of `diff` by output name. Raises SnapshotDiffError for a diff that is not
    unified, names an output not in `names`, or names one twice."""
    rows = lines_of(diff)
    found: dict[str, Section] = {}
    at = 0
    while at < len(rows):
        row = rows[at]
        if row.startswith(PREAMBLE) or not row.strip():
            at += 1
            continue
        if (
            not row.startswith(b"--- ")
            or at + 1 >= len(rows)
            or not rows[at + 1].startswith(b"+++ ")
        ):
            raise SnapshotDiffError(f"line {at + 1} of the expected diff is not a file header")
        before = _name(row[4:], names)
        after = _name(rows[at + 1][4:], names)
        if ABSENT in (before, after) and before == after:
            raise SnapshotDiffError("the expected diff has a section with no output on either side")
        if ABSENT not in (before, after) and before != after:
            raise SnapshotDiffError("the expected diff renames an output")
        name = (after if before == ABSENT else before).decode()
        if name in found:
            raise SnapshotDiffError(f"the expected diff has two sections for {name}")
        at += 2
        hunks: list[Hunk] = []
        while at < len(rows) and rows[at].startswith(b"@@"):
            hunk, at = _hunk(rows, at, name)
            hunks.append(hunk)
        if not hunks:
            raise SnapshotDiffError(f"the section for {name} in the expected diff has no hunk")
        found[name] = Section(before == ABSENT, after == ABSENT, tuple(hunks))
    if not found:
        raise SnapshotDiffError("the expected diff has no section")
    return found


def _apply(name: str, base: bytes | None, section: Section) -> bytes | None:
    if section.creates != (base is None):
        raise SnapshotDiffError(
            f"the expected diff creates {name}, which the base output has"
            if section.creates
            else f"the expected diff changes {name}, which the base output does not have"
        )
    source = lines_of(base)
    made: list[bytes] = []
    cursor = 0
    for number, hunk in enumerate(section.hunks, 1):
        index = hunk.start if not hunk.old else hunk.start - 1
        if index < cursor or index + len(hunk.old) > len(source):
            raise SnapshotDiffError(
                f"hunk {number} of {name} in the expected diff is out of place in the base output"
            )
        for offset, line in enumerate(hunk.old):
            if source[index + offset] != line:
                raise SnapshotDiffError(
                    f"hunk {number} of {name} in the expected diff does not match the base "
                    f"output at line {index + offset + 1}"
                )
        made += source[cursor:index] + list(hunk.new)
        cursor = index + len(hunk.old)
    made += source[cursor:]
    if section.deletes:
        if made:
            raise SnapshotDiffError(f"the expected diff deletes {name} but leaves lines in it")
        return None
    return b"".join(line + b"\n" for line in made)


def expected_outputs(base: Outputs, diff: bytes, names: Sequence[str]) -> dict[str, bytes | None]:
    """What each output must equal when the change in `diff` is made to `base`, whose keys are
    `names`. An output the diff leaves alone must equal its base. Raises SnapshotDiffError when
    the diff does not apply exactly."""
    sections = parse(diff, names)
    return {
        name: _apply(name, normalized(base.get(name)), sections[name])
        if name in sections
        else normalized(base.get(name))
        for name in names
    }
