"""relay-controller: carry a queued run through its tasks on this machine."""

import argparse
import os
import sys
from pathlib import Path

from relay_controller.candidate_scan import parse_command
from relay_controller.identity import add_commit_as
from relay_controller.local import ControllerError, carry
from relay_controller.scripted import ScriptedWorker, ScriptError, load_script
from relay_controller.session import Isolation
from relay_domain.states import RunState
from relay_store.backend import open_backend
from relay_store.errors import StoreError
from relay_store.gitio import GitError
from relay_store.records import resolve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="relay-controller", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "run", help="work a run with a scripted worker in place of a model, then stop"
    )
    run.add_argument("run", help="run id, or the start of one")
    run.add_argument(
        "--script", type=Path, required=True, help="JSON file of file edits per task and attempt"
    )
    run.add_argument(
        "--store",
        type=Path,
        default=None,
        help="directory holding submitted inputs and runs (default: $RELAY_STORE or ~/.relay/store); "
        "without it and RELAY_STORE, RELAY_TABLE_NAME, RELAY_INPUTS_BUCKET, and "
        "RELAY_EVIDENCE_BUCKET select DynamoDB and S3",
    )
    add_commit_as(run)
    run.add_argument(
        "--candidate-scan",
        metavar="COMMAND",
        default=os.environ.get("RELAY_CANDIDATE_SCAN"),
        help="run COMMAND COMMIT_SUBJECT PATH... on the lines each candidate adds before its "
        "checks; COMMIT_SUBJECT holds the commit subject and is always the first path "
        "(default: $RELAY_CANDIDATE_SCAN); a nonzero exit refuses the candidate",
    )
    args = parser.parse_args(argv)
    try:
        script = load_script(args.script)
        backend = open_backend(args.store)
        record = carry(
            backend.records,
            backend.inputs,
            backend.scratch,
            resolve(backend.records, args.run),
            lambda workspace: ScriptedWorker(script, workspace.commit_all),
            identity=args.commit_as,
            candidate_scan=parse_command(args.candidate_scan),
            isolation=Isolation.SCRIPTED,
        )
    except (ScriptError, StoreError, ControllerError, GitError, OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    print(f"run {record.run_id}  {record.state.value}")
    return 0 if record.state is RunState.PUBLISHING else 1
