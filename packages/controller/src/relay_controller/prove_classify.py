"""What a check's first run on the pinned commit says about the check."""

import os
import re
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise

from relay_controller.check_result import Executed
from relay_controller.held_out import matches
from relay_domain.acceptance import CheckAdapter, CheckDefinition, CheckOutcome

REASON_CHARS = 200
PYTEST_FAILED = 1
NO_TEST_RAN = re.compile(rb"no tests ran|collected 0 items|no tests collected")
PYTEST_PROGRAMS = ("pytest", "py.test")
PYTHONS = re.compile(r"python[0-9.]*")
NOT_RUNNABLE = frozenset({CheckAdapter.DOCUMENT_BUILD, CheckAdapter.CLAIM_MAP})


class Kind(StrEnum):
    FAILS = "fails"
    PASSES = "passes"
    WRONG_REASON = "wrong_reason"
    NOT_EXECUTED = "not_executed"


@dataclass(frozen=True)
class Verdict:
    kind: Kind
    status: int | None
    reason: str


def clipped(reason: str) -> str:
    one = " ".join(reason.split())
    return one if len(one) <= REASON_CHARS else one[: REASON_CHARS - 3] + "..."


def is_pytest(argv: tuple[str, ...]) -> bool:
    """Whether the program is pytest, directly, as `python -m pytest`, or under `uv run`."""
    if not argv:
        return False
    program = os.path.basename(argv[0])
    if program in PYTEST_PROGRAMS:
        return True
    if PYTHONS.fullmatch(program):
        return any(a == "-m" and b == "pytest" for a, b in pairwise(argv[1:]))
    if program in ("uv", "uvx"):
        rest = argv[1:]
        stop = rest.index("--") if "--" in rest else len(rest)
        for at, token in enumerate(rest[:stop]):
            if os.path.basename(token) in PYTEST_PROGRAMS or (
                PYTHONS.fullmatch(os.path.basename(token)) and is_pytest(rest[at:])
            ):
                return True
    return False


def _status(status: int | None) -> str:
    return "no exit status" if status is None else f"exit status {status}"


def _held_out_reason(status: int | None, found: int | None) -> str:
    counted = "" if found is None else f", {found} pattern match{'' if found == 1 else 'es'}"
    return f"{_status(status)}{counted}"


def _verdict(
    kind: Kind, definition: CheckDefinition, status: int | None, found: int | None, reason: str
) -> Verdict:
    """`reason` for an ordinary check; for a held-out one only the status and the match count."""
    if definition.held_out is not None:
        reason = _held_out_reason(status, found)
    return Verdict(kind, status, clipped(reason))


def classify(
    definition: CheckDefinition, executed: Executed | None, detail: str, output: bytes
) -> Verdict:
    """Sort one command check's run. `executed` is None when the runner was never reached,
    with `detail` saying why; `output` is what the check wrote, read here and never returned."""
    if executed is None:
        return _verdict(Kind.WRONG_REASON, definition, None, None, detail)
    status = executed.status
    if executed.outcome is CheckOutcome.PASSED:
        return _verdict(Kind.PASSES, definition, status, None, "passed on the pinned commit")
    if executed.fault is not None or executed.outcome is not CheckOutcome.FAILED:
        return _verdict(Kind.WRONG_REASON, definition, status, None, executed.detail)
    found = None
    if definition.feedback_pattern is not None:
        found = len(matches(definition.feedback_pattern, output)[0])
    wrong = None
    if is_pytest(definition.argv) and status not in (0, PYTEST_FAILED):
        wrong = f"pytest exited with status {status}, which is not a test failure"
    elif NO_TEST_RAN.search(output):
        wrong = "the output shows no test ran"
    elif found == 0:
        wrong = "the output never matches the feedback pattern"
    if wrong is not None:
        return _verdict(Kind.WRONG_REASON, definition, status, found, wrong)
    return _verdict(Kind.FAILS, definition, status, found, executed.detail)


def nothing_runs(definition: CheckDefinition) -> Verdict:
    return Verdict(Kind.WRONG_REASON, None, f"nothing can run a {definition.adapter.value} check")
