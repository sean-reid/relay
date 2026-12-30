"""relay-controller: carry a queued run through its tasks on this machine."""

import argparse
import os
import sys
from pathlib import Path

from relay_controller.backfill import backfill
from relay_controller.candidate_scan import parse_command
from relay_controller.evidence import HELP
from relay_controller.evidence import mode as evidence_mode
from relay_controller.grade_main import add_grade_options, grade_command
from relay_controller.identity import add_commit_as
from relay_controller.local import ControllerError, carry
from relay_controller.loop_main import add_loop_options, loop
from relay_controller.prove_main import add_prove_options, prove_command
from relay_controller.questions import waiting_lines, workability
from relay_controller.scripted import ScriptedWorker, ScriptError, load_script
from relay_controller.vet_main import add_vet_options, vet_command
from relay_controller.watch_main import add_watch_options, watch
from relay_domain.commandline import parse
from relay_domain.states import RunState
from relay_publish.publish import PublishError
from relay_store.backend import open_backend
from relay_store.errors import StoreError
from relay_store.gitio import GitError
from relay_store.records import resolve

ASKED_FOR = (RunState.PUBLISHING, RunState.PAUSED, RunState.CANCELLED)


def _store_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--store",
        type=Path,
        default=None,
        help="directory holding submitted inputs and runs (default: $RELAY_STORE or ~/.relay/store); "
        "without it and RELAY_STORE, RELAY_TABLE_NAME, RELAY_INPUTS_BUCKET, and "
        "RELAY_EVIDENCE_BUCKET select DynamoDB and S3",
    )


def _scripted_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--script", type=Path, required=True, help="JSON file of file edits per task and attempt"
    )
    _store_option(parser)
    add_commit_as(parser)
    parser.add_argument(
        "--candidate-scan",
        metavar="COMMAND",
        default=os.environ.get("RELAY_CANDIDATE_SCAN"),
        help="run COMMAND COMMIT_SUBJECT PATH... on the lines each candidate adds before its "
        "checks; COMMIT_SUBJECT holds the commit subject and is always the first path "
        "(default: $RELAY_CANDIDATE_SCAN); a nonzero exit refuses the candidate",
    )


def main(argv: list[str] | None = None, prog: str | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=prog.rsplit(" ", 1)[0] if prog else "relay-controller",
        description=__doc__,
        epilog=f"environment: {HELP}",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "run", help="work a run with a scripted worker in place of a model, then stop"
    )
    run.add_argument("run", help="run id, or the start of one")
    _scripted_options(run)
    looping = commands.add_parser(
        "loop",
        help="work every live run one step at a time with a scripted worker, and publish the "
        "ones that pass, until stopped",
    )
    _scripted_options(looping)
    add_loop_options(looping)
    watching = commands.add_parser(
        "watch",
        help="tell the owner's phone when the loop's heartbeat shows it stopped or hung",
    )
    _store_option(watching)
    add_watch_options(watching)
    summarise = commands.add_parser(
        "summarise",
        help="write the summary each run's card shows, for runs that have none",
    )
    _store_option(summarise)
    summarise.add_argument(
        "--all",
        action="store_true",
        help="write a fresh summary for every run; without it a run that already has one is "
        "left as it is",
    )
    proving = commands.add_parser(
        "prove",
        help="run each check of a prepared handoff on its pinned commit and show that it fails",
    )
    add_prove_options(proving)
    vetting = commands.add_parser(
        "vet",
        help="trace each requirement of a prepared handoff to the checks that cover it; "
        "advisory, free, and offline",
    )
    add_vet_options(vetting)
    grading = commands.add_parser(
        "grade",
        help="run the tests a change adds over the base code and at head, and say which of them "
        "fail before the change; free and makes no model call",
    )
    add_grade_options(grading)
    args = parse(parser, commands, argv, prog)
    if args.command in ("run", "loop", "prove", "grade"):
        try:
            evidence_mode()
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
    if args.command == "prove":
        return prove_command(args)
    if args.command == "vet":
        return vet_command(args)
    if args.command == "grade":
        return grade_command(args)
    if args.command == "summarise":
        try:
            return 1 if backfill(open_backend(args.store), args.all) else 0
        except (StoreError, OSError) as error:
            print(error, file=sys.stderr)
            return 2
    if args.command == "watch":
        try:
            return watch(args)
        except (StoreError, OSError, ValueError) as error:
            print(error, file=sys.stderr)
            return 2
    if args.command == "loop":
        try:
            return loop(args)
        except (
            ScriptError,
            StoreError,
            ControllerError,
            GitError,
            PublishError,
            OSError,
            ValueError,
        ) as error:
            print(error, file=sys.stderr)
            return 2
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
            scripted=True,
            evidence=backend.evidence,
            control=backend.control,
            bundles=backend.bundles,
            notes=backend.notes,
        )
    except (ScriptError, StoreError, ControllerError, GitError, OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    print(f"run {record.run_id}  {record.state.value}")
    if record.state is RunState.NEEDS_INPUT:
        for line in waiting_lines(workability(backend.records, record), record.run_id):
            print(line)
    return 0 if record.state in ASKED_FOR else 1
