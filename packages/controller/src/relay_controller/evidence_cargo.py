"""The report `cargo test` writes: every test binary it starts has its `test result:` line."""

import os
import re
from collections.abc import Sequence
from pathlib import Path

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
RESULT = re.compile(r"^test result: ", re.MULTILINE)
HARNESS_OFF = re.compile(r"harness\s*=\s*false")
SKIPPED = frozenset({"vendor", "target", ".git", "node_modules"})
MAX_MANIFESTS = 2000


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


def harnessless(tree: Path) -> bool:
    """Whether a manifest of the tree turns a test harness off, or there are too many to read
    or one cannot be read. Such a target starts and prints no `test result:` line."""
    seen = 0
    for root, directories, files in os.walk(tree):
        directories[:] = [name for name in directories if name not in SKIPPED]
        if "Cargo.toml" not in files:
            continue
        seen += 1
        try:
            text = (Path(root) / "Cargo.toml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return True
        if seen > MAX_MANIFESTS or HARNESS_OFF.search(text):
            return True
    return False


def incomplete(text: str) -> str | None:
    """What the report lacks when more test binaries started than printed a result, else None.
    Cargo's headers go to stderr and the results to stdout, which the log interleaves in no
    fixed order, so the lines are counted and never paired."""
    clean = ANSI.sub("", text)
    started = sum(1 for line in clean.splitlines() if STARTED.match(line))
    finished = len(RESULT.findall(clean))
    if finished >= started:
        return None
    return (
        f"cargo test started {started} test binar{'y' if started == 1 else 'ies'} and its "
        f"output shows {finished} test result line{'' if finished == 1 else 's'}"
    )
