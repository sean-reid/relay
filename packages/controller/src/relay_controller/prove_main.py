"""`relay-controller prove DIR`: show that each check of a handoff fails on the pinned commit."""

import argparse
import contextlib
import signal
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import FrameType

from relay_controller.prove import prove
from relay_controller.prove_handoff import NotReadyError, load_handoff
from relay_controller.prove_report import as_json, as_table
from relay_controller.workspace import WorkspaceError
from relay_store.gitio import GitError

NOT_READY = 2
BROKE = 3
STOPPERS = (signal.SIGTERM, signal.SIGHUP)


def add_prove_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("directory", type=Path, help="a handoff directory that prepare made ready")
    parser.add_argument("--json", action="store_true", help="print one JSON document")


@contextlib.contextmanager
def _terminating() -> Iterator[None]:
    """Turn SIGTERM and SIGHUP into an exit that unwinds, so temporary trees are removed."""

    def stop(signum: int, frame: FrameType | None) -> None:
        raise SystemExit(128 + signum)

    previous = {number: signal.signal(number, stop) for number in STOPPERS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def prove_command(args: argparse.Namespace) -> int:
    with _terminating():
        try:
            handoff = load_handoff(args.directory)
        except NotReadyError as error:
            print(f"not a ready handoff: {error}", file=sys.stderr)
            return NOT_READY
        try:
            with tempfile.TemporaryDirectory(prefix="relay-prove-") as scratch:
                report = prove(handoff, Path(scratch))
        except (WorkspaceError, GitError, OSError) as error:
            print(f"prove failed on a ready handoff: {error}", file=sys.stderr)
            return BROKE
    print(as_json(report) if args.json else as_table(report))
    return 0 if report.proven else 1
