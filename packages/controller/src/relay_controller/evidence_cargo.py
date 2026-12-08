"""The report `cargo test` writes: every test binary it starts has its `test result:` line."""

import posixpath
import re
from collections.abc import Collection, Sequence

BOOLEANS = frozenset(
    {
        "--lib",
        "--bins",
        "--tests",
        "--doc",
        "--workspace",
        "--all",
        "--no-fail-fast",
        "--offline",
        "--locked",
        "--frozen",
        "--release",
        "-r",
        "--all-features",
        "--no-default-features",
    }
)
VALUED = frozenset(
    {
        "--bin",
        "--test",
        "-p",
        "--package",
        "--exclude",
        "--features",
        "-F",
        "--manifest-path",
        "--profile",
        "-j",
        "--jobs",
    }
)
TEST_BOOLEANS = frozenset(
    {"--nocapture", "--show-output", "--ignored", "--include-ignored", "--exact", "-q", "--quiet"}
)
TEST_VALUED = frozenset({"--test-threads", "--skip"})
FORMATS = ("pretty", "terse")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
STARTED = re.compile(r"^(?: {5}Running (?!`)| {3}Doc-tests ).")
RESULT = re.compile(r"test result: ")
OPENING = re.compile(r"running \d+ tests?$")
RUNNING = re.compile(r"^ {5}Running (?:unittests )?(.+?) \(([^()]+)\)$")


def _libtest_known(args: Sequence[str]) -> bool:
    at = 0
    while at < len(args):
        word = args[at]
        at += 1
        name, equals, value = word.partition("=")
        if name == "--format":
            given = value if equals else (args[at] if at < len(args) else "")
            at += 0 if equals else 1
            if given not in FORMATS:
                return False
        elif name in TEST_VALUED:
            at += 0 if equals else 1
        elif word.startswith("-") and word not in TEST_BOOLEANS:
            return False
    return True


def known(args: Sequence[str]) -> bool:
    """Whether every option of the command is one whose effect on the report is known."""
    at = 0
    while at < len(args):
        word = args[at]
        at += 1
        if word == "--":
            return _libtest_known(args[at:])
        name, equals, _ = word.partition("=")
        if name in VALUED:
            at += 0 if equals else 1
        elif word.startswith("-") and word not in BOOLEANS:
            return False
    return True


def _exempt(line: str, exempt: Collection[str]) -> bool:
    found = RUNNING.match(line)
    return found is not None and posixpath.normpath(found.group(1)) in exempt


def _finished(lines: Sequence[str]) -> int:
    """How many result lines have a `running N tests` line before them that no other result line
    has used. The harness prints one before its result, so a line a test or a target without the
    harness prints on its own does not make up for a binary that printed neither."""
    opened = finished = 0
    for line in lines:
        if OPENING.search(line):
            opened += 1
        elif RESULT.search(line) and opened:
            opened -= 1
            finished += 1
    return finished


def incomplete(text: str, exempt: Collection[str] = (), why: list[str] | None = None) -> str | None:
    """What the report lacks when more test binaries started than printed a result, else None.
    Cargo's headers go to stderr and the results to stdout, which the log interleaves in no
    fixed order, so the lines are counted and never paired. A binary named in `exempt` has its
    harness off and is not counted when it starts. When something is exempt and a `Running` line
    does not read as `Running <path> (<binary>)`, which binary it is cannot be told: no judgment.
    A target with its harness off that prints a whole harness report is not told from a run."""
    clean = ANSI.sub("", text)
    lines = [line for line in clean.splitlines() if STARTED.match(line)]
    if exempt and any(
        line.startswith("     Running") and RUNNING.match(line) is None for line in lines
    ):
        if why is not None:
            why.append("a Running line does not name its binary, so the exempt ones are unknown")
        return None
    started = sum(1 for line in lines if not _exempt(line, exempt))
    finished = _finished(clean.splitlines())
    if finished >= started:
        return None
    return (
        f"cargo test started {started} test binar{'y' if started == 1 else 'ies'} and its "
        f"output shows {finished} test result line{'' if finished == 1 else 's'}"
    )
