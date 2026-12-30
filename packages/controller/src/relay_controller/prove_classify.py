"""What a check's first run on the pinned commit says about the check."""

import re
from dataclasses import dataclass
from enum import StrEnum

from relay_controller.check_result import (
    MEMORY_KILLED,
    SCRATCH_OVER,
    SIGNALS,
    Executed,
    Fault,
)
from relay_controller.evidence_lean import arguments as lean_arguments
from relay_controller.held_out import try_matches
from relay_controller.runners import Runner, invocation, is_cargo, is_js_test_run, is_pytest
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import NODE_ENVIRONMENTS

REASON_CHARS = 200
PYTEST_FAILED = 1
CANNOT_RUN = (126, 127)
NO_TEST_RAN = re.compile(
    rb"no tests ran|collected 0 items|no tests collected|Ran 0 tests|no test files|"
    rb"running 0 tests"
)
TESTS_RAN = re.compile(rb"running [1-9]\d* tests?")
CARGO_FAILED = 101
CARGO_TEST_FAILED = re.compile(rb"^test result: FAILED|^test .+ \.\.\. FAILED", re.MULTILINE)
TEST_FILE = r"\S+\.[cm]?[jt]sx?"
JS_TEST_FAILED = re.compile(
    rb"^[ \t]*Tests:?\s[^\n]*\b[1-9]\d* failed"
    + rb"|^[ \t]*[1-9]\d* failing\b"
    + rb'|"numFailedTests":\s*[1-9]|^[ \t]*"failures":\s*[1-9]'
    + rb"|^\xe2\x9c\x96 (?!"
    + TEST_FILE.encode()
    + rb" \().+ \([0-9.]+m?s\)$"
    + rb"|^not ok \d+ - (?!"
    + TEST_FILE.encode()
    + rb"$)",
    re.MULTILINE,
)
NPM_NO_PACKAGE = re.compile(
    rb"npm error code (?:ENOTCACHED|E404)|could not determine executable to run", re.IGNORECASE
)
PYTEST_SHAPED = re.compile(rb"collected \d+ items?|\b\d+ (?:passed|failed|errors?)\b")
PYTEST_FAILURE = re.compile(rb"^FAILED |\b[1-9]\d* failed\b", re.MULTILINE)
PYTEST_BROKEN = re.compile(
    rb"ERROR collecting|errors? during collection|No module named '?pytest"
    rb"|ImportError while loading conftest|Error importing plugin|^ERROR [^\s:]+\.py(?: - |$)",
    re.MULTILINE,
)


BROKE_COLLECTING = "pytest broke before or while collecting tests"
BUILD_FAILED = "the build did not get as far as running a test"
RUNNER_NOT_REACHED = "the runner did not get as far as running a test"
UNRUN = (BROKE_COLLECTING, BUILD_FAILED, RUNNER_NOT_REACHED)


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
    caution: str | None = None
    note: str | None = None
    environment: bool = False
    timed_out: bool = False
    unrun: bool = False


def clipped(reason: str) -> str:
    one = " ".join(reason.split())
    return one if len(one) <= REASON_CHARS else one[: REASON_CHARS - 3] + "..."


def _held_out_reason(status: int | None, found: int | None) -> str:
    said = "no exit status" if status is None else f"exit status {status}"
    if found is None:
        return said
    return f"{said}, {found} distinct pattern match{'' if found == 1 else 'es'}"


def _verdict(
    kind: Kind,
    definition: CheckDefinition,
    status: int | None,
    reason: str,
    found: int | None = None,
    caution: str | None = None,
    note: str | None = None,
    reproduced: bool | None = None,
    environment: bool = False,
    timed_out: bool = False,
    unrun: bool = False,
) -> Verdict:
    """`reason` for an ordinary check; for a held-out one only the status, the match count and
    whether the reported failure was matched. `environment` says the sandbox, not the check, is
    why the run did not show a failure."""
    if definition.held_out is not None:
        reason = _held_out_reason(status, found)
        if reproduced is not None:
            reason += f", matches the reported failure: {'yes' if reproduced else 'no'}"
    return Verdict(kind, status, clipped(reason), caution, note, environment, timed_out, unrun)


def _reproduces(pattern: str, output: bytes) -> bool | None:
    """Whether a line of the output matches `pattern`; None when the matcher gave no answer."""
    counted = try_matches(pattern, output)
    return None if counted is None else bool(counted[0]) or counted[1] > 0


def _cargo_failure(definition: CheckDefinition, status: int | None) -> bool:
    """Whether cargo exited with the status it uses for a failed test or build."""
    return status == CARGO_FAILED and is_cargo(definition)


def _wrong_status(status: int | None) -> str | None:
    if status in CANNOT_RUN:
        return f"exit status {status}: the command could not run"
    if status is not None and status in SIGNALS:
        return f"exit status {status}: the command was killed by a signal"
    if status == 0:
        return "the command exited 0 and a required output was missing"
    return None


def _pytest_problem(status: int | None, output: bytes) -> str | None:
    if PYTEST_BROKEN.search(output):
        return BROKE_COLLECTING
    if status != PYTEST_FAILED:
        return f"pytest exited with status {status}, which is not a test failure"
    if not PYTEST_FAILURE.search(output):
        if b"ModuleNotFoundError" in output:
            return BROKE_COLLECTING
        return "pytest exited 1 but no test is shown failing"
    return None


def classify(
    definition: CheckDefinition,
    executed: Executed | None,
    detail: str,
    output: bytes,
    recorded: CheckOutcome | None = None,
    names_read: bool = False,
) -> Verdict:
    """Sort one command check's run. `names_read` says the held-out files of a Lean check
    declare test names. `executed` is None when the runner was never reached,
    with `detail` saying why; `recorded` is the outcome of the run's own record; `output` is
    what the check wrote, read here and never returned."""
    if executed is None:
        return _verdict(Kind.WRONG_REASON, definition, None, detail, environment=True)
    status = executed.status
    if executed.outcome is CheckOutcome.PASSED:
        if recorded is CheckOutcome.FAILED:
            return _verdict(
                Kind.WRONG_REASON,
                definition,
                status,
                "it passed on its exit status, but its test report is incomplete, so it fails",
                caution=clipped(detail),
            )
        return _verdict(Kind.PASSES, definition, status, "passed on the pinned commit")
    if executed.fault is not None or executed.outcome is not CheckOutcome.FAILED:
        return _verdict(
            Kind.WRONG_REASON,
            definition,
            status,
            executed.detail,
            environment=True,
            timed_out=executed.fault is Fault.TIMED_OUT,
        )
    if recorded is CheckOutcome.ENVIRONMENT_ERROR:
        return _verdict(
            Kind.WRONG_REASON,
            definition,
            status,
            "the run could not be completed",
            environment=True,
        )
    if executed.detail.startswith((MEMORY_KILLED, SCRATCH_OVER)):
        return _verdict(Kind.WRONG_REASON, definition, status, executed.detail, environment=True)
    if (problem := _wrong_status(status)) is not None:
        return _verdict(
            Kind.WRONG_REASON,
            definition,
            status,
            problem,
            environment=status in CANNOT_RUN or status in SIGNALS,
        )
    cargo = is_cargo(definition)
    js = is_js_test_run(definition)
    pytest = is_pytest(definition.argv) or (
        not (cargo or js) and PYTEST_SHAPED.search(output) is not None
    )
    found = None
    wrong = None
    broken = False
    if definition.environment in NODE_ENVIRONMENTS and NPM_NO_PACKAGE.search(output):
        wrong = "npm could not find a package to run"
        broken = True
    elif NO_TEST_RAN.search(output) and not (cargo and TESTS_RAN.search(output)):
        wrong = "the output shows no test ran"
    elif pytest:
        wrong = _pytest_problem(status, output)
    if wrong is None and definition.feedback_pattern is not None:
        counted = try_matches(definition.feedback_pattern, output)
        if counted is None:
            return _verdict(
                Kind.WRONG_REASON, definition, status, "the pattern matcher gave no answer"
            )
        found = len(counted[0]) + counted[1]
        if found == 0:
            wrong = "the output never matches the feedback pattern"
    if wrong is None and cargo and not CARGO_TEST_FAILED.search(output):
        wrong = BUILD_FAILED
    if wrong is None and js and not JS_TEST_FAILED.search(output):
        wrong = RUNNER_NOT_REACHED
    if wrong is not None:
        return _verdict(
            Kind.WRONG_REASON,
            definition,
            status,
            wrong,
            found,
            environment=broken,
            unrun=wrong in UNRUN,
        )
    reproduced = None
    if definition.expected_failure is not None:
        reproduced = _reproduces(definition.expected_failure, output)
        if reproduced is None:
            return _verdict(
                Kind.WRONG_REASON, definition, status, "the pattern matcher gave no answer", found
            )
        if not reproduced:
            said = clipped(output.decode(errors="replace"))
            return _verdict(
                Kind.WRONG_REASON,
                definition,
                status,
                f"it failed but not for the reported reason: {said}",
                found,
                reproduced=False,
            )
    caution = None
    if status != 1 and not pytest and not _cargo_failure(definition, status):
        caution = f"exit status {status} is not 1, so read the output"
    note = None
    if (
        definition.feedback_pattern is not None
        and invocation(definition).runner is Runner.UNKNOWN
        and not (names_read and lean_arguments(definition) is not None)
    ):
        note = "the worker is never shown what the pattern matches, only declared test names"
    return _verdict(
        Kind.FAILS, definition, status, executed.detail, found, caution, note, reproduced
    )
