"""relay-worker: carry a queued run with agent sessions in containers."""

import argparse
import contextlib
import os
import signal
import sys
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path

from relay_cli import config as env_file
from relay_controller.candidate_scan import parse_command
from relay_controller.evidence import HELP
from relay_controller.evidence import mode as evidence_mode
from relay_controller.identity import add_commit_as
from relay_controller.loop_main import add_loop_options, channel_from_environment, positive, seconds
from relay_controller.main import ASKED_FOR
from relay_controller.questions import waiting_lines, workability
from relay_controller.scripted import Script, load_script
from relay_domain.states import RunState
from relay_gateway.proxy_config import PROVIDER_KEY_ENV
from relay_store.backend import open_backend
from relay_store.records import resolve
from relay_worker.images_hygiene import list_images, prune_images
from relay_worker.images_main import build_images, short_names
from relay_worker.images_registry import publish_images, pull_images
from relay_worker.lifecycle_main import lifecycle_beat
from relay_worker.loop_main import DEFAULT_CONCURRENT, work_loop
from relay_worker.run import Overrides, RefusedError, work_run
from relay_worker.summary import attempt_lines


def _usd(text: str) -> Decimal:
    try:
        amount = Decimal(text)
    except InvalidOperation:
        amount = Decimal(-1)
    if not amount.is_finite() or amount <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive amount in USD")
    return amount


def _count(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive whole number")
    return int(text)


def _options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--store",
        type=Path,
        default=None,
        help="directory holding submitted inputs and runs (default: $RELAY_STORE or ~/.relay/store); "
        "without it and RELAY_STORE, RELAY_TABLE_NAME, RELAY_INPUTS_BUCKET, and "
        "RELAY_EVIDENCE_BUCKET select DynamoDB and S3",
    )
    parser.add_argument(
        "--month-limit-usd",
        type=_usd,
        required=True,
        help="most the gateway may spend this UTC calendar month, in USD; spend already "
        "recorded in the store's evidence, for every run, counts against it",
    )
    parser.add_argument("--model", help="model for every task, in place of its route's")
    parser.add_argument("--effort", help="effort for every task, in place of its route's")
    parser.add_argument(
        "--max-turns",
        type=_count,
        help="turns an attempt may take, in place of its route's",
    )
    parser.add_argument(
        "--max-output-tokens",
        type=_count,
        help="output tokens a request may ask for, in place of its route's",
    )
    parser.add_argument(
        "--ignore-damaged-evidence",
        action="store_true",
        help="start although evidence in the store cannot be read or local evidence cannot be "
        "uploaded; the spend recorded there is not counted",
    )
    parser.add_argument(
        "--provider-base",
        metavar="URL",
        help="send the gateway's requests here instead of the provider's API, and the provider "
        "key with them, so only https or http to this machine is accepted; "
        "for tests and dry runs against relay_gateway.fake_provider",
    )
    parser.add_argument(
        "--script",
        type=Path,
        metavar="FILE",
        help="play the JSON file's file edits per task and attempt in place of a model, with "
        "the same checks in containers: no gateway starts, no provider key is read, and "
        "nothing is spent; it cannot be combined with --model, --effort, --max-turns, "
        "--max-output-tokens, or --provider-base",
    )
    add_commit_as(parser)
    parser.add_argument(
        "--candidate-scan",
        metavar="COMMAND",
        default=os.environ.get("RELAY_CANDIDATE_SCAN"),
        help="run COMMAND COMMIT_SUBJECT PATH... on the lines each candidate adds before its "
        "checks; COMMIT_SUBJECT holds the commit subject and is always the first path "
        "(default: $RELAY_CANDIDATE_SCAN); a nonzero exit refuses the candidate",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="relay-worker", description=__doc__, epilog=f"environment: {HELP}"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "run",
        help="work a run with agent sessions in containers, spending real money (with --script, "
        "with a script and spending none)",
        description="Work a queued run: every attempt is an agent session in a container "
        "behind the metering gateway, and every check runs in a container. Needs Docker "
        "and RELAY_PROVIDER_API_KEY, from the environment or ~/.relay/env, which --script does "
        "not need. A run that was interrupted can be carried again.",
    )
    run.add_argument("run", help="run id, or the start of one")
    _options(run)
    loop = commands.add_parser(
        "loop",
        help="work every live run with agent sessions in containers until stopped",
        description="Work the store's live runs, up to --max-concurrent attempts at a time, for as "
        "long as it is left running: attempts and checks run in containers behind one metering "
        "gateway, and "
        "finished runs are published. Needs RELAY_PROVIDER_API_KEY, from the environment or "
        "~/.relay/env, which --script does not. "
        "Runs wait while Docker is "
        "away. SIGTERM, or a second Ctrl-C, removes the containers of the attempts in progress "
        "and holds them as stopped by the host, which takes up to 30 seconds, then exits 130; the "
        "first Ctrl-C lets them finish for up to four minutes, then does the same and stops. "
        "Exits 3 when the gateway stops serving, "
        "2 when it refuses to start, 4 when another loop took over the store, 5 when it could not "
        "confirm the store lock, 10 when it stopped for want of work (see --exit-when-idle), "
        "11 when another loop already holds the store lock, 12 when it could not clear the "
        "lifecycle record at the start, and 1 when it stopped for want of work but could not "
        "record that in the store. When the month's limit is reached the "
        "whole store is paused until the next UTC month, or until you start again with a larger "
        "--month-limit-usd.",
    )
    _options(loop)
    add_loop_options(loop)
    loop.add_argument(
        "--exit-when-idle",
        type=seconds,
        metavar="SECONDS",
        help="exit with status 10 once the loop has had nothing to do for this long, with nothing "
        "due within 20 minutes and every notice settled, after writing a record of why it "
        "stopped to the store",
    )
    loop.add_argument(
        "--max-concurrent",
        type=positive,
        default=DEFAULT_CONCURRENT,
        metavar="COUNT",
        help="the most runs with an attempt going at once (default: %(default)s); a step starts "
        "only when the machine's memory, CPUs and free disk have room for it, and one bigger "
        "than the machine runs alone",
    )
    loop.add_argument(
        "--min-uptime",
        type=seconds,
        default=0.0,
        metavar="SECONDS",
        help="with --exit-when-idle, do not exit before the loop has been up this long",
    )
    images = commands.add_parser(
        "images",
        help="manage the sandbox images",
        description="Manage the sandbox images the environments name.",
    )
    actions = images.add_subparsers(dest="action", required=True)
    build = actions.add_parser(
        "build",
        help="build the sandbox images that are missing",
        description="Build the sandbox image of each NAME, or of every environment when no NAME "
        "is given, unless its tag exists, and print each tag with built or present. Needs "
        "Docker, no store, and no provider key. Exits 1 when Docker does not answer or a build "
        "fails, and 2 for a name no environment has.",
    )
    build.add_argument(
        "names", nargs="*", metavar="NAME", help=f"one of {', '.join(short_names())}"
    )
    pull = actions.add_parser(
        "pull",
        help="pull every sandbox image that is missing from the install's registry",
        description="Pull each sandbox image the environments name, unless its tag exists, "
        "from the ECR repository whose digest /relay/images/<image> holds, and tag it as this "
        "release computes. Needs Docker, the aws command line with credentials, and no store. "
        "Exits 3 when an image is not published for this release yet and nothing else failed, "
        "and 1 when Docker does not answer, a pull fails or the build of this release failed to "
        "publish an image.",
    )
    pull.add_argument(
        "--no-room",
        action="store_true",
        help="do not free disk space first, for a pull that repeats while images are awaited",
    )
    actions.add_parser(
        "publish",
        help="build and push the sandbox images to the install's registry",
        description="For each sandbox image the environments name, push it to its ECR "
        "repository, building it first unless the repository already holds its tag, and write "
        "the digest to /relay/images/<image>. Run by the install's build project, which gives "
        "the repositories in RELAY_IMAGE_REPOSITORIES. Exits 1 when Docker does not answer or an "
        "image fails; the others are still published.",
    )
    actions.add_parser(
        "list",
        help="print each sandbox image, its tags, and the build cache size",
        description="Print each sandbox image name with its tags, which tag the installed "
        "release builds, and sizes, then the build cache size. Changes nothing. Exits 1 when "
        "Docker does not answer.",
    )
    actions.add_parser(
        "prune",
        help="remove sandbox images the installed release no longer builds",
        description="Remove every local image under a sandbox image name whose tag is not the "
        "one the installed release computes, except images a container uses. Touches no other "
        "repository. Exits 1 when Docker does not answer, a current tag cannot be computed, or "
        "a removal fails.",
    )
    lifecycle = commands.add_parser(
        "lifecycle",
        help="write the loop's life signs to the store",
        description="Write the loop's life signs to the store's lifecycle record.",
    )
    beat = lifecycle.add_subparsers(dest="action", required=True).add_parser(
        "beat",
        help="say in the store that the loop on this machine is alive",
        description="Read the loop's local heartbeat and, when the loop is alive by it, write a "
        "beat to the store's lifecycle record. Exits 0 when it wrote one or when no loop is "
        "alive, and 1 when the store refuses.",
    )
    beat.add_argument(
        "--store",
        type=Path,
        default=None,
        help="directory holding the store (default: $RELAY_STORE or ~/.relay/store); without it "
        "and RELAY_STORE, RELAY_TABLE_NAME, RELAY_INPUTS_BUCKET, and RELAY_EVIDENCE_BUCKET "
        "select DynamoDB and S3",
    )
    return parser


MODEL_OPTIONS = ("model", "effort", "max_turns", "max_output_tokens", "provider_base")


def _script_of(args: argparse.Namespace) -> Script | None:
    """The script `--script` names; raises `RefusedError` when a model option comes with it."""
    if args.script is None:
        return None
    given = [f"--{name.replace('_', '-')}" for name in MODEL_OPTIONS if getattr(args, name)]
    if given:
        raise RefusedError(
            f"--script calls no model, so it cannot be combined with {', '.join(given)}"
        )
    os.environ.pop(PROVIDER_KEY_ENV, None)
    return load_script(args.script)


def _provider_key() -> None:
    """Take the provider key from the env file agentctl reads, unless the environment sets it."""
    if os.environ.get(PROVIDER_KEY_ENV):
        return
    path = os.environ.get("RELAY_ENV_FILE")
    found = env_file.read(Path(path) if path else env_file.default_path())
    if found.get(PROVIDER_KEY_ENV):
        os.environ[PROVIDER_KEY_ENV] = found[PROVIDER_KEY_ENV]


def _terminate(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "images":
        if args.action == "pull":
            return pull_images(room=not args.no_room)
        if args.action == "build":
            return build_images(names=args.names)
        actions = {
            "list": list_images,
            "prune": prune_images,
            "publish": publish_images,
        }
        return actions[args.action]()
    if args.command == "lifecycle":
        return lifecycle_beat(args.store)
    overrides = Overrides(args.model, args.effort, args.max_turns, args.max_output_tokens)
    on_main = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGTERM, _terminate) if on_main else signal.SIG_DFL
    try:
        evidence_mode()
        script = _script_of(args)
        if script is None:
            _provider_key()
        channel = channel_from_environment() if args.command == "loop" else None
        backend = open_backend(args.store)
        if args.command == "loop":
            return work_loop(
                backend,
                month_limit_usd=args.month_limit_usd,
                routes=overrides.apply(),
                api_base=args.provider_base,
                ignore_damaged_evidence=args.ignore_damaged_evidence,
                identity=args.commit_as,
                candidate_scan=parse_command(args.candidate_scan),
                remote=args.remote,
                once=args.once,
                interval=args.interval,
                channel=channel,
                script=script,
                exit_when_idle=args.exit_when_idle,
                min_uptime=args.min_uptime,
                max_concurrent=args.max_concurrent,
            )
        with contextlib.redirect_stdout(sys.stderr):
            record = work_run(
                backend.records,
                backend.inputs,
                backend.scratch,
                resolve(backend.records, args.run),
                evidence=backend.evidence,
                month_limit_usd=args.month_limit_usd,
                routes=overrides.apply(),
                api_base=args.provider_base,
                ignore_damaged_evidence=args.ignore_damaged_evidence,
                identity=args.commit_as,
                candidate_scan=parse_command(args.candidate_scan),
                control=backend.control,
                loop_lock=backend.loop_lock,
                bundles=backend.bundles,
                notes=backend.notes,
                script=script,
            )
        lines = attempt_lines(backend.records, backend.evidence, record.run_id)
    except KeyboardInterrupt:
        print("interrupted; run the same command again to resume", file=sys.stderr)
        return 130
    except Exception as error:
        print(error, file=sys.stderr)
        return 2
    finally:
        if on_main:
            signal.signal(signal.SIGTERM, previous)
    print(f"run {record.run_id}  {record.state.value}")
    if record.state is RunState.NEEDS_INPUT:
        lines = [*waiting_lines(workability(backend.records, record), record.run_id), *lines]
    for line in lines:
        print(line)
    return 0 if record.state in ASKED_FOR else 1
