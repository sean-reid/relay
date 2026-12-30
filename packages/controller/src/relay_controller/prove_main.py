"""`relay-controller prove DIR`: show that each check of a handoff fails on the pinned commit."""

import argparse
import contextlib
import signal
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType

from relay_controller.blind_feedback import blind_checks, blind_warning
from relay_controller.container import available
from relay_controller.crashes import DiskFullError
from relay_controller.deps_types import DependencyError, DependencyOutageError, refused
from relay_controller.dockerio import SandboxError
from relay_controller.environments import UnknownEnvironmentError, container_sandboxes
from relay_controller.mutate_reference import UnreadableReferenceError
from relay_controller.prove import prove
from relay_controller.prove_handoff import Handoff, NotReadyError, load_handoff
from relay_controller.prove_notes import propose_all
from relay_controller.prove_reference import KINDS, plan, prove_reference
from relay_controller.prove_reference import as_json as reference_json
from relay_controller.prove_reference import as_table as reference_table
from relay_controller.prove_report import (
    LOCAL_NOTE,
    as_json,
    as_table,
    evidence_notes,
    expectation_notes,
    fakes_notes,
)
from relay_controller.prove_runner import (
    CONTAINER,
    LOCAL_RUNNER,
    RUNNERS,
    DockerUnavailableError,
    cache_root,
    recorded_runner,
    runner_for,
)
from relay_controller.reference_step import load_reference
from relay_controller.sandbox_labels import sandbox_labels
from relay_controller.vet_runner import container_runner, installed_runner, remove_ours
from relay_controller.workspace import Workspace, WorkspaceError
from relay_store.gitio import GitError

NOT_READY = 2
BROKE = 3
NO_DOCKER = 4
BAD_LOCK = 5
DISK_FULL = "free space and rerun prove"
MAX_RUNS = 50
STOPPERS = (signal.SIGTERM, signal.SIGHUP)


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _runs(text: str) -> int:
    if not text.isdigit() or not 1 <= int(text) <= MAX_RUNS:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number from 1 to {MAX_RUNS}")
    return int(text)


def add_prove_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("directory", type=Path, help="a handoff directory that prepare made ready")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument(
        "--runner",
        choices=RUNNERS,
        default=CONTAINER,
        help="container runs each check in the image of its environment, as a worker does, and "
        "needs Docker; local runs it on this machine with this machine's tools (default: "
        "container)",
    )
    parser.add_argument(
        "--store",
        type=Path,
        default=None,
        help="where a note about a failing environment is proposed (default: $RELAY_STORE or "
        "~/.relay/store, or the cloud tables when the environment names them)",
    )
    parser.add_argument(
        "--fakes",
        action="store_true",
        help="also rerun each failing check against trivial wrong implementations of the files "
        "its task may write (Python only), and grade a check that passes with one as weak",
    )
    parser.add_argument(
        "--reference",
        type=Path,
        metavar="REF",
        help="instead of proving that checks fail, lay the solution in directory REF over the "
        "tree of each code and proof task and run every check, held-out ones included, in the "
        "task's image with no network and no model. Checks that cannot run on a solution, such "
        "as document and claim-map checks, are listed as not run. Exits 1 unless every check "
        "passes on every run. Needs Docker",
    )
    parser.add_argument(
        "--runs",
        type=_runs,
        default=1,
        metavar="N",
        help="with --reference, run every check N times with the same inputs and report how "
        "many runs each passed, to catch a flaky check or a limit too tight for a correct "
        "solution (default: 1)",
    )


@contextlib.contextmanager
def terminating() -> Iterator[None]:
    """Turn SIGTERM and SIGHUP into an exit that unwinds, so temporary trees are removed."""

    def stop(signum: int, frame: FrameType | None) -> None:
        raise SystemExit(128 + signum)

    previous = {number: signal.signal(number, stop) for number in STOPPERS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _refused(args: argparse.Namespace) -> str | None:
    if args.reference is None:
        return "--runs needs --reference" if args.runs != 1 else None
    if args.fakes or args.runner != CONTAINER:
        return "--reference runs in the task's image and takes neither --fakes nor --runner local"
    return None


def _reference_command(args: argparse.Namespace, handoff: Handoff) -> int:
    try:
        if not plan(handoff)[0]:
            print("no check to run", file=sys.stderr)
            return NOT_READY
        reference = load_reference(args.reference, handoff, KINDS)
        if not available():
            raise DockerUnavailableError("--reference needs Docker, which does not answer")
        with tempfile.TemporaryDirectory(prefix="relay-prove-") as scratch:
            workspace = Workspace(Path(scratch) / "install", datetime.now(UTC))
            workspace.import_bundle(handoff.bundle, handoff.commit)
            try:
                sandboxes = container_sandboxes(sandbox_labels(Path(scratch)))
                with installed_runner(
                    container_runner(sandboxes, handoff), handoff, workspace
                ) as runner:
                    report = prove_reference(
                        handoff, runner, reference, Path(scratch), args.runs, _say
                    )
            except BaseException:
                remove_ours()
                raise
    except UnreadableReferenceError as error:
        print(f"cannot read the reference: {error}", file=sys.stderr)
        return NOT_READY
    except DependencyError as error:
        print(refused(error), file=sys.stderr)
        return BAD_LOCK
    except DependencyOutageError as error:
        print(f"dependencies could not be fetched: {error}", file=sys.stderr)
        return BROKE
    except DockerUnavailableError as error:
        print(error, file=sys.stderr)
        return NO_DOCKER
    except DiskFullError as error:
        print(f"{DISK_FULL}: {error}", file=sys.stderr)
        return BROKE
    except (WorkspaceError, GitError, SandboxError, UnknownEnvironmentError, OSError) as error:
        print(f"prove failed on a ready handoff: {error}", file=sys.stderr)
        return BROKE
    print(reference_json(report) if args.json else reference_table(report))
    return 0 if report.proven else 1


def prove_command(args: argparse.Namespace) -> int:
    refused_flags = _refused(args)
    if refused_flags is not None:
        print(refused_flags, file=sys.stderr)
        return NOT_READY
    with terminating():
        try:
            handoff = load_handoff(args.directory)
        except NotReadyError as error:
            print(f"not a ready handoff: {error}", file=sys.stderr)
            return NOT_READY
        if args.reference is not None:
            return _reference_command(args, handoff)
        repository = handoff.manifest.source.repository
        problems: list[str] = []
        try:
            with tempfile.TemporaryDirectory(prefix="relay-prove-") as scratch:
                runner, recorded = runner_for(args.runner, handoff, Path(scratch))
                prepare = getattr(runner, "prepare", None)
                report = prove(
                    handoff,
                    Path(scratch),
                    runner,
                    None if prepare is None else prepare(cache_root(), _say),
                    args.fakes,
                    problems.append,
                )
                report = replace(report, runner=recorded_runner(handoff, recorded, report))
        except DependencyError as error:
            if args.runner == CONTAINER:
                propose_all(repository, [refused(error)], args.store, _say)
            print(refused(error), file=sys.stderr)
            return BAD_LOCK
        except DependencyOutageError as error:
            print(f"dependencies could not be fetched: {error}", file=sys.stderr)
            return BROKE
        except DockerUnavailableError as error:
            print(error, file=sys.stderr)
            return NO_DOCKER
        except DiskFullError as error:
            print(f"{DISK_FULL}: {error}", file=sys.stderr)
            return BROKE
        except (WorkspaceError, GitError, SandboxError, UnknownEnvironmentError, OSError) as error:
            print(f"prove failed on a ready handoff: {error}", file=sys.stderr)
            return BROKE
    if report.runner == CONTAINER:
        propose_all(repository, problems, args.store, _say)
    if report.runner == LOCAL_RUNNER:
        print(LOCAL_NOTE, file=sys.stderr)
    for check_id in blind_checks(handoff.acceptance.checks, handoff.held_out):
        print(blind_warning(check_id), file=sys.stderr)
    if args.json:
        for note in [*evidence_notes(report), *expectation_notes(report), *fakes_notes(report)]:
            print(note, file=sys.stderr)
    print(as_json(report) if args.json else as_table(report))
    return 0 if report.proven else 1
