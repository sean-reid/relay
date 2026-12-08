"""The report `node --test` prints, set against the tests the check's trusted files declare.

A file that exits 0 at load is reported as one line naming the file, the same as an empty file, so
the report alone says nothing. The tests that files covered by the check's protected paths or
landed by its held-out overlay declare at their top level are listed from those files, from the
named files or from the default search of a bare `node --test`; one the report shows no result
line for is noted. A report whose summary counts more results than the text shows gives no
judgment, and lines beyond the summary's count are said to leave a complete-looking report
uncertain.
"""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path

from relay_controller.expected_files import ExpectedTest, Overlay
from relay_controller.expected_tests import expected_tests
from relay_domain.acceptance import CheckDefinition

ANSI = re.compile(r"\x1b\[[0-9;]*m")
MARKS = "\u2714\u2716\ufe63"
INFO = "\u2139"
RESULT = re.compile(rf"^([ \t]*)[{MARKS}] (.+) \(\d+(?:\.\d+)?ms\)(?: # .*)?$", re.MULTILINE)
COUNT = re.compile(rf"^{INFO} (tests|suites) (\d+)$", re.MULTILINE)
DENIED = ("--test-reporter", "--experimental-config-file", "--experimental-default-config-file")
SHOWN = 3


def known(args: Sequence[str]) -> bool:
    """Whether no option changes the format of the report or where settings are read from."""
    return not any(arg.startswith(DENIED) for arg in args)


def listed(
    definition: CheckDefinition, tree: Path, files: Mapping[str, Path] | None
) -> tuple[ExpectedTest, ...] | None:
    """The tests the check's trusted files declare. The held-out files are read where the overlay
    would put them: only their text is trusted, and the tree does not have them."""
    if definition.held_out is None:
        return expected_tests(definition, tree)
    if not files:
        return None
    return expected_tests(definition, tree, files, Overlay(tree, files))


def _top_level(text: str) -> tuple[Counter[str], int] | None:
    """The titles with a result line at the top level, and how many result lines the summary does
    not count. None when the summary is missing or counts more results than the text shows. A
    line a test prints that reads as a result only adds to the surplus: it can hide a missing
    test and never makes one up."""
    clean = ANSI.sub("", text).replace("\r", "")
    counts = {name: int(number) for name, number in COUNT.findall(clean)}
    found = RESULT.findall(clean)
    if set(counts) != {"tests", "suites"}:
        return None
    surplus = len(found) - counts["tests"] - counts["suites"]
    if surplus < 0:
        return None
    return Counter(name.strip() for indent, name in found if not indent), surplus


def accounted(text: str) -> bool:
    """Whether the summary of the report counts no more results than the text shows."""
    return _top_level(text) is not None


def incomplete(
    text: str, expected: Sequence[ExpectedTest], why: list[str] | None = None
) -> str | None:
    """What the report lacks when a listed test has no result line, else None. A report the
    summary does not account for is not judged. With more result lines than the summary counts,
    a test with no line is still named, and a report that looks complete is said to be uncertain."""
    read = _top_level(text)
    if read is None:
        if why is not None:
            why.append("the summary does not account for the result lines")
        return None
    ran, surplus = read
    wanted = Counter(test.name.strip() for test in expected)
    missing = [test for test in expected if ran[test.name.strip()] < wanted[test.name.strip()]]
    if not missing:
        if surplus and why is not None:
            why.append(f"{surplus} result-like lines beyond the summary may be a test's own output")
        return None
    shown = ", ".join(f"{test.name} in {test.group}" for test in missing[:SHOWN])
    more = f" and {len(missing) - SHOWN} more" if len(missing) > SHOWN else ""
    return (
        f"node --test printed no result for {len(missing)} of {len(expected)} listed "
        f"test{'' if len(expected) == 1 else 's'}: {shown}{more}"
    )
