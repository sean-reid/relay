"""`relay-controller prove DIR`: show that each check of a handoff fails on the pinned commit."""

import argparse
import contextlib
import signal
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import FrameType

from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.prove import prove
from relay_controller.prove_handoff import NotReadyError, load_handoff
from relay_controller.prove_report import as_json, as_table
from relay_controller.workspace import WorkspaceError
from relay_store.gitio import GitError

NOT_READY = 2


def add_prove_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("directory", type=Path, help="a handoff directory that prepare made ready")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument(
        "--container",
        action="store_true",
        help="run each check in the container of its environment, as relay-worker does",
    )


def _runner(container: bool) -> CheckRunner:
    if not container:
        return LOCAL
    from relay_controller.container_checks import ContainerRunner
    from relay_controller.environments import Sandboxes

    return ContainerRunner(Sandboxes())


@contextlib.contextmanager
def _terminating() -> Iterator[None]:
    """Turn SIGTERM into an exit that unwinds, so temporary trees are removed."""

    def stop(signum: int, frame: FrameType | None) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def prove_command(args: argparse.Namespace) -> int:
    try:
        handoff = load_handoff(args.directory)
    except NotReadyError as error:
        print(f"not a ready handoff: {error}", file=sys.stderr)
        return NOT_READY
    try:
        with _terminating(), tempfile.TemporaryDirectory(prefix="relay-prove-") as scratch:
            report = prove(handoff, Path(scratch), _runner(args.container))
    except (WorkspaceError, GitError, OSError) as error:
        print(f"cannot prove {args.directory}: {error}", file=sys.stderr)
        return NOT_READY
    print(as_json(report) if args.json else as_table(report))
    return 0 if report.proven else 1
