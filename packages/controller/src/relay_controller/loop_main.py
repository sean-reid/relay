"""The `relay-controller loop` command: the loop wired to the clock, the signals, and a script."""

import argparse
import contextlib
import os
import signal
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from types import FrameType

from relay_controller.autopublish import AutoPublisher
from relay_controller.candidate_scan import parse_command
from relay_controller.channels import DASHBOARD_VARIABLE, Channel, pushover_from_environment
from relay_controller.loop import DEFAULT_INTERVAL, run_loop
from relay_controller.messages import join_link
from relay_controller.notices import FileNotifier, Notice
from relay_controller.scripted import ScriptedWorker, load_script
from relay_controller.session import ControllerError
from relay_controller.sns_channel import TOPIC_VARIABLE, sns_from_environment
from relay_publish.publish import refuse_option_like
from relay_store.backend import open_backend
from relay_store.loop_lock_hold import holding

STOPS = (signal.SIGTERM, signal.SIGINT)


@contextlib.contextmanager
def stopping(stopped: threading.Event, numbers: tuple[int, ...] = STOPS) -> Iterator[None]:
    """The first of `numbers` asks the loop to stop after its step; a second one raises through."""

    def handle(number: int, frame: FrameType | None) -> None:
        if stopped.is_set():
            raise KeyboardInterrupt
        stopped.set()

    before = {number: signal.signal(number, handle) for number in numbers}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError("the interval must be more than zero seconds")
    return value


def positive(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("the count must be at least one")
    return value


def channel_from_environment() -> Channel | None:
    """The owner's phone as the environment configures it; a bad dashboard address raises `ValueError`.

    The owner topic when `RELAY_NOTICE_TOPIC_ARN` is set, else Pushover from its two variables.
    """
    dashboard = os.environ.get(DASHBOARD_VARIABLE)
    if dashboard:
        join_link(dashboard, "/")
    return sns_from_environment(os.environ) or pushover_from_environment(os.environ)


def add_loop_options(parser: argparse.ArgumentParser) -> None:
    parser.epilog = (
        f"The owner's phone is told through the owner topic when {TOPIC_VARIABLE} is set, else "
        "through Pushover when PUSHOVER_API_TOKEN and PUSHOVER_USER_KEY are set; "
        "RELAY_DASHBOARD_URL is the address its links open."
    )
    parser.add_argument(
        "--once", action="store_true", help="make one cycle over the live runs, then exit"
    )
    parser.add_argument(
        "--interval",
        type=seconds,
        default=DEFAULT_INTERVAL,
        metavar="SECONDS",
        help="the longest pause between cycles (default: %(default)s); it is shorter when "
        "something is due sooner",
    )
    parser.add_argument(
        "--remote",
        default=None,
        help="where to push each run's branch (default: the repository's own GitHub remote)",
    )


def loop(args: argparse.Namespace) -> int:
    """Run the loop with the scripted worker for every run; returns the exit code."""
    script = load_script(args.script)
    refuse_option_like(args.remote)
    channel = channel_from_environment()
    backend = open_backend(args.store)
    stopped = threading.Event()

    def clock() -> datetime:
        return datetime.now(UTC)

    def pause(seconds: float) -> None:
        stopped.wait(seconds)

    publisher = AutoPublisher(backend, clock, pause, args.remote)
    notifier = FileNotifier(backend.scratch.root)
    try:
        with (
            stopping(stopped),
            holding(
                backend.loop_lock,
                clock,
                stopped,
                lambda line: print(line, file=sys.stderr, flush=True),
                lambda sentence, at: notifier.notify(Notice("", "", sentence, 1, at)),
                ControllerError,
            ) as store_lock,
        ):
            status = run_loop(
                backend,
                lambda workspace: ScriptedWorker(script, workspace.commit_all),
                publisher=publisher,
                clock=clock,
                sleep=pause,
                notifier=notifier,
                stop=lambda: store_lock.check(clock()) or stopped.is_set(),
                candidate_scan=parse_command(args.candidate_scan),
                identity=args.commit_as,
                scripted=True,
                once=args.once,
                interval=args.interval,
                channel=channel,
            )
            store_lock.check(clock())
            return store_lock.status or status
    finally:
        publisher.close()
