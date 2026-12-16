"""`relay-controller grade REPOSITORY`: show whether the tests a change adds mean anything."""

import argparse
import sys
import tempfile
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.deps_types import DependencyError, DependencyOutageError, refused
from relay_controller.grade import GradeError, grade
from relay_controller.grade_report import as_json, as_table
from relay_controller.prove_main import terminating
from relay_controller.prove_runner import (
    CONTAINER,
    LOCAL_RUNNER,
    RUNNERS,
    DockerUnavailableError,
    cache_root,
    runner_in,
)
from relay_domain.environments import ENVIRONMENT_NAMES, LEAN_ENVIRONMENTS
from relay_domain.testfiles import Language

LOCAL_NOTE = (
    "runner: local; the tests ran on this machine with its tools, not in the worker's image"
)
MAX_TIMEOUT = 6 * 3600
USAGE = 2
BROKE = 3
NO_DOCKER = 4
BAD_LOCK = 5


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


HELP = """\
Runs the test files the head adds or changes over the merge base, then at head, and says for each
test that was added or edited whether it fails at base and passes at head (meaningful), already
passes at base, fails at head, fails to import or build at base, or could not be read.

Exit codes:
  0  at least one test is meaningful, and none passes at base, fails at head or is unreadable
  1  at least one test passes at base, fails at head or is unreadable
  2  the request could not be graded (a bad revision, tests in several languages)
  3  an unexpected error, or the run broke
  4  Docker is not answering
  5  the dependency lock could not be used
  6  nothing could be shown: no changed tests, or only tests that fail to load or are not judged

Results are read from the test report. Task code that forges a whole consistent report, or one
that kills the run, can still mislead it.
"""


def _timeout(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number of seconds") from None
    if not 1 <= value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_TIMEOUT} seconds")
    return value


def add_grade_options(parser: argparse.ArgumentParser) -> None:
    parser.description = HELP
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    parser.add_argument("repository", type=Path, help="a git repository; it is only read")
    parser.add_argument("--base", required=True, help="the commit the change is made against")
    parser.add_argument("--head", default="HEAD", help="the commit that has the change")
    parser.add_argument(
        "--language",
        choices=[language.value for language in Language],
        help="the sandbox language, when the changed test files do not name one",
    )
    parser.add_argument(
        "--environment",
        choices=[name for name in ENVIRONMENT_NAMES if name not in LEAN_ENVIRONMENTS],
        help="the sandbox image, when the language's default lacks a tool the tests need; python "
        "runs in shell@project, which has no git or compiler, and generic@1 has both",
    )
    parser.add_argument(
        "--runner",
        choices=RUNNERS,
        default=CONTAINER,
        help="container runs the tests in the worker's image and needs Docker; local runs them "
        "on this machine (default: container)",
    )
    parser.add_argument("--timeout", type=_timeout, default=900, help="seconds each run may take")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument(
        "test_command",
        metavar="TEST_COMMAND",
        nargs="+",
        help="the test command, after --; it runs at the base with only the head's test files "
        "laid over it, and again at head",
    )


def grade_command(args: argparse.Namespace) -> int:
    language = Language(args.language) if args.language else None
    with terminating():
        try:
            with tempfile.TemporaryDirectory(prefix="relay-grade-") as scratch:

                def runner(names: list[str]) -> CheckRunner:
                    return runner_in(args.runner, names, Path(scratch))

                grading = grade(
                    args.repository,
                    args.base,
                    args.head,
                    tuple(args.test_command),
                    Path(scratch),
                    runner,
                    cache_root() if args.runner == CONTAINER else None,
                    language,
                    args.timeout,
                    _say,
                    args.environment,
                )
        except GradeError as error:
            print(error, file=sys.stderr)
            return USAGE
        except DependencyError as error:
            print(refused(error), file=sys.stderr)
            return BAD_LOCK
        except DependencyOutageError as error:
            print(f"dependencies could not be fetched: {error}", file=sys.stderr)
            return BROKE
        except DockerUnavailableError as error:
            print(error, file=sys.stderr)
            return NO_DOCKER
        except Exception as error:
            print(f"grade failed: {type(error).__name__}: {error}", file=sys.stderr)
            return BROKE
    if grading.runner == LOCAL_RUNNER:
        print(LOCAL_NOTE, file=sys.stderr)
    print(as_json(grading) if args.json else as_table(grading))
    return grading.exit_code
