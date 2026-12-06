"""What a check's first run on the pinned commit says about the check."""

import contextlib
import os
import re
import shlex
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise

from relay_controller.check_result import MEMORY_KILLED, SIGNALS, Executed
from relay_controller.held_out import try_matches
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import NODE, RUST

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
    rb"^\s*Tests\s[^\n]*\b[1-9]\d* failed"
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
JS_RUNNER_PROGRAMS = ("npm", "pnpm", "yarn")
JS_TEST_SCRIPT = re.compile(r"test(?::.*)?")
PYTEST_SHAPED = re.compile(rb"collected \d+ items?|\b\d+ (?:passed|failed|errors?)\b")
PYTEST_FAILURE = re.compile(rb"^FAILED |\b[1-9]\d* failed\b", re.MULTILINE)
PYTEST_BROKEN = re.compile(
    rb"ERROR collecting|errors? during collection|No module named '?pytest|ModuleNotFoundError"
)
PYTEST_PROGRAMS = ("pytest", "py.test")
PYTHONS = re.compile(r"python[0-9.]*")
SHELLS = ("sh", "bash", "dash", "zsh")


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


def clipped(reason: str) -> str:
    one = " ".join(reason.split())
    return one if len(one) <= REASON_CHARS else one[: REASON_CHARS - 3] + "..."


def _direct(argv: tuple[str, ...]) -> bool:
    if not argv:
        return False
    program = os.path.basename(argv[0])
    if program in PYTEST_PROGRAMS:
        return True
    if PYTHONS.fullmatch(program):
        modules = {f"-m{name}" for name in PYTEST_PROGRAMS}
        return any(token in modules for token in argv[1:]) or any(
            a == "-m" and b in PYTEST_PROGRAMS for a, b in pairwise(argv[1:])
        )
    if program in ("uv", "uvx"):
        rest = argv[1:]
        if "--" in rest:
            return _direct(rest[rest.index("--") + 1 :])
        return any(_direct(rest[at:]) for at in range(len(rest)))
    return False


def is_pytest(argv: tuple[str, ...]) -> bool:
    """Whether the program is pytest: directly, as `python -m pytest`, under `uv run`, or the
    script of `sh -c`."""
    if _direct(argv):
        return True
    if argv and os.path.basename(argv[0]) in SHELLS and "-c" in argv:
        try:
            words = shlex.split(argv[argv.index("-c") + 1])
        except (IndexError, ValueError):
            return False
        return any(_direct(tuple(words[at:])) for at in range(len(words)))
    return False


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
) -> Verdict:
    """`reason` for an ordinary check; for a held-out one only the status and the match count."""
    if definition.held_out is not None:
        reason = _held_out_reason(status, found)
    return Verdict(kind, status, clipped(reason), caution)


ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})


def _command_programs(words: list[str]) -> list[str]:
    """The basename of the program a command starts, past NAME=VALUE words and through `env`."""
    rest = list(words)
    while rest and (ASSIGNMENT.match(rest[0]) or rest[0].startswith("-")):
        rest.pop(0)
    if not rest:
        return []
    if os.path.basename(rest[0]) == "env":
        return [os.path.basename(rest[0]), *_command_programs(rest[1:])]
    return [os.path.basename(rest[0])]


def _programs(argv: tuple[str, ...]) -> list[str]:
    """The programs in command position: argv[0], what `env` runs, and the first word of each
    command in an `sh -c` script. An argument is never a command."""
    found = _command_programs(list(argv))
    if argv and os.path.basename(argv[0]) in SHELLS and "-c" in argv:
        try:
            lexer = shlex.shlex(argv[argv.index("-c") + 1], posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except (IndexError, ValueError):
            return found
        command: list[str] = []
        for token in [*tokens, ";"]:
            if token in SEPARATORS:
                found += _command_programs(command)
                command = []
            else:
                command.append(token)
    return found


def _is_cargo(definition: CheckDefinition) -> bool:
    """Whether the check is cargo's, whose "0 passed; 3 failed" lines only look like pytest's.

    A check pytest runs never is. Every other check in the Rust environment is; elsewhere cargo
    must be in command position, as the program, after `env`, or at the start of a command in an
    `sh -c` script.
    """
    if is_pytest(definition.argv):
        return False
    if definition.environment == RUST:
        return True
    return "cargo" in _programs(definition.argv)


def _words(argv: tuple[str, ...]) -> list[str]:
    """Every word of the command line, and of the script of an `sh -c`."""
    words = list(argv)
    if argv and os.path.basename(argv[0]) in SHELLS and "-c" in argv:
        with contextlib.suppress(IndexError, ValueError):
            words += shlex.split(argv[argv.index("-c") + 1])
    return [os.path.basename(word) for word in words]


def _is_js_test_run(definition: CheckDefinition) -> bool:
    """Whether the check runs vitest or node --test in the Node environment, directly or through
    an npm test script. A type check or a linter there reads as any other command."""
    if definition.environment != NODE or is_pytest(definition.argv):
        return False
    words = _words(definition.argv)
    if "vitest" in words or ("node" in words and "--test" in words):
        return True
    return any(word in JS_RUNNER_PROGRAMS for word in words) and any(
        JS_TEST_SCRIPT.fullmatch(word) for word in words
    )


def _cargo_failure(definition: CheckDefinition, status: int | None) -> bool:
    """Whether cargo exited with the status it uses for a failed test or build."""
    return status == CARGO_FAILED and _is_cargo(definition)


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
        return "pytest broke before or while collecting tests"
    if status != PYTEST_FAILED:
        return f"pytest exited with status {status}, which is not a test failure"
    if not PYTEST_FAILURE.search(output):
        return "pytest exited 1 but no test is shown failing"
    return None


def classify(
    definition: CheckDefinition,
    executed: Executed | None,
    detail: str,
    output: bytes,
    recorded: CheckOutcome | None = None,
) -> Verdict:
    """Sort one command check's run. `executed` is None when the runner was never reached,
    with `detail` saying why; `recorded` is the outcome of the run's own record; `output` is
    what the check wrote, read here and never returned."""
    if executed is None:
        return _verdict(Kind.WRONG_REASON, definition, None, detail)
    status = executed.status
    if executed.outcome is CheckOutcome.PASSED:
        return _verdict(Kind.PASSES, definition, status, "passed on the pinned commit")
    if executed.fault is not None or executed.outcome is not CheckOutcome.FAILED:
        return _verdict(Kind.WRONG_REASON, definition, status, executed.detail)
    if recorded is CheckOutcome.ENVIRONMENT_ERROR:
        return _verdict(Kind.WRONG_REASON, definition, status, "the run could not be completed")
    if executed.detail == MEMORY_KILLED:
        return _verdict(Kind.WRONG_REASON, definition, status, MEMORY_KILLED)
    if (problem := _wrong_status(status)) is not None:
        return _verdict(Kind.WRONG_REASON, definition, status, problem)
    cargo = _is_cargo(definition)
    js = _is_js_test_run(definition)
    pytest = is_pytest(definition.argv) or (
        not (cargo or js) and PYTEST_SHAPED.search(output) is not None
    )
    found = None
    wrong = None
    if definition.environment == NODE and NPM_NO_PACKAGE.search(output):
        wrong = "npm could not find a package to run"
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
        wrong = "the build did not get as far as running a test"
    if wrong is None and js and not JS_TEST_FAILED.search(output):
        wrong = "the runner did not get as far as running a test"
    if wrong is not None:
        return _verdict(Kind.WRONG_REASON, definition, status, wrong, found)
    caution = None
    if status != 1 and not pytest and not _cargo_failure(definition, status):
        caution = f"exit status {status} is not 1, so read the output"
    return _verdict(Kind.FAILS, definition, status, executed.detail, found, caution)
