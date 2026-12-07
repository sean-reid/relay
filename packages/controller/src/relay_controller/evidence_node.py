"""The report `node --test` prints, set against the tests the check's trusted files declare.

A file that exits 0 at load is reported as one line naming the file, the same as an empty file, so
the report alone says nothing. The tests that files covered by the check's protected paths or
landed by its held-out overlay declare at their top level are listed from those files; one the
report shows no result line for is noted. Any report the reader does not fully account for gives
no judgment.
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


def _top_level(text: str) -> Counter[str] | None:
    """The titles with a result line at the top level, or None when the report is not one whose
    every result line the summary accounts for."""
    clean = ANSI.sub("", text).replace("\r", "")
    counts = {name: int(number) for name, number in COUNT.findall(clean)}
    found = RESULT.findall(clean)
    if set(counts) != {"tests", "suites"} or len(found) != counts["tests"] + counts["suites"]:
        return None
    return Counter(name.strip() for indent, name in found if not indent)


def accounted(text: str) -> bool:
    """Whether the report is one whose every result line the summary accounts for."""
    return _top_level(text) is not None


def incomplete(text: str, expected: Sequence[ExpectedTest]) -> str | None:
    """What the report lacks when a listed test has no result line, else None."""
    ran = _top_level(text)
    if ran is None:
        return None
    wanted = Counter(test.name.strip() for test in expected)
    missing = [test for test in expected if ran[test.name.strip()] < wanted[test.name.strip()]]
    if not missing:
        return None
    shown = ", ".join(f"{test.name} in {test.group}" for test in missing[:SHOWN])
    more = f" and {len(missing) - SHOWN} more" if len(missing) > SHOWN else ""
    return (
        f"node --test printed no result for {len(missing)} of {len(expected)} listed "
        f"test{'' if len(expected) == 1 else 's'}: {shown}{more}"
    )
