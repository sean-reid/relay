"""The report `relay-lean-test` prints: its last line, written after every Lean process it
started has ended, so code that ran inside one cannot print what follows it.

The runner appends canary tests that must fail to each file, so code that writes the report file,
redefines the test syntax or an instance, or ends the run early is refused; code that recognises
the real test names can still pass, and a held-out check is the defence. The runner also refuses a panic and a sorry in the test file, and
lists the project sources whose compiled module uses a sorry or an axiom under `flagged`.

The report line is `relay-lean-test: ` and a JSON object whose `finished` is true when every file
compiled to the end, and whose `files` maps each file named on the command line to its tests.
"""

import json
import os
import posixpath
from collections.abc import Collection, Sequence

from relay_domain.acceptance import CheckDefinition
from relay_domain.environments import LEAN_ENVIRONMENTS

PROGRAM = "relay-lean-test"
PREFIX = f"{PROGRAM}: "
TREE = "/work"


def arguments(definition: CheckDefinition) -> tuple[str, ...] | None:
    """What follows the program when the check starts it directly in the Lean environment."""
    argv = definition.argv
    if definition.environment not in LEAN_ENVIRONMENTS or os.path.basename(argv[0]) != PROGRAM:
        return None
    return tuple(argv[1:])


def named(args: Sequence[str]) -> list[str] | None:
    """The test files the arguments name, or None when they are not `[-R ROOT] FILE...`."""
    rest = list(args)
    if rest[:1] == ["-R"]:
        rest = rest[2:]
    if not rest or any(word.startswith("-") for word in rest):
        return None
    return list(dict.fromkeys(posixpath.normpath(word) for word in rest))


def incomplete(text: str, files: Sequence[str]) -> str | None:
    """What the report lacks when the check passed: the last report line is missing, is not
    finished, names other files than the arguments, or records a test that did not pass."""
    lines = [line for line in text.splitlines() if line.startswith(PREFIX + "{")]
    if not lines:
        return f"{PROGRAM} passed without printing its report"
    try:
        report = json.loads(lines[-1][len(PREFIX) :])
        done = report["finished"] is True
        tests = report["files"]
        counts = {name: [t["passed"] is True for t in found] for name, found in tests.items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        return f"{PROGRAM} printed a report that cannot be read"
    if not done:
        return f"{PROGRAM} passed with a report that is not finished"
    if sorted(counts) != sorted(set(files)):
        return f"{PROGRAM} reported other files than the ones it was given"
    for name in files:
        if not counts[name]:
            return f"{PROGRAM} reported no test of {name}"
        if not all(counts[name]):
            return f"{PROGRAM} passed with a failed test in {name}"
    return None


REASONS = {
    "sorry": "uses sorry",
    "axiom": "declares an axiom",
    "forgery": (
        "hooks syntax it does not declare (a macro, elaborator or parser on a built-in or the "
        "test library's syntax) or declares a RelayTest name"
    ),
    "instance": "declares an instance for a type it does not define",
}


def root(args: Sequence[str]) -> str:
    """The `-R` root the arguments name, `.` when they name none."""
    rest = list(args)
    return rest[1] if rest[:1] == ["-R"] and len(rest) > 1 else "."


def flagged(text: str, touched: Collection[str], base: str = ".") -> str | None:
    """The sources the report lists as flagged that are among `touched`, the
    paths the attempt changed that its task may write, or None when there are none. The report
    names sources under the `-R` root, `base`, which may be given as an absolute path
    under the directory the sandbox mounts the tree at. Raises ValueError when the report has no list of
    them or `base` cannot be placed in the tree."""
    lines = [line for line in text.splitlines() if line.startswith(PREFIX + "{")]
    try:
        listed = json.loads(lines[-1][len(PREFIX) :])["flagged"]
    except (IndexError, ValueError, KeyError, TypeError):
        raise ValueError("no list of flagged sources") from None
    base = posixpath.normpath(base)
    if base == TREE or base.startswith(TREE + "/"):
        base = posixpath.relpath(base, TREE)
    if not isinstance(listed, list) or base == ".." or base.startswith(("/", "../")):
        raise ValueError("flagged sources cannot be placed in the tree")
    found = []
    for item in listed:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        path = posixpath.normpath(posixpath.join(base, item["path"]))
        reason = item.get("reason")
        if path in touched:
            found.append(
                f"{path} {REASONS.get(reason, 'is flagged') if isinstance(reason, str) else 'is flagged'}"
            )
    return ", ".join(sorted(found)) if found else None
