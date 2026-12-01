"""The `relay-controller watch` command: the watcher wired to the clocks, the signals, and Pushover."""

import argparse
import os
import sys
import threading
import time
from datetime import UTC, datetime

from relay_controller.channels import DASHBOARD_VARIABLE, pushover_from_environment
from relay_controller.loop_main import seconds, stopping
from relay_controller.messages import join_link
from relay_controller.watching import Finding, Verdict, Watcher
from relay_store.backend import open_backend

DEFAULT_INTERVAL = 60.0
INTERRUPTED = 130
EXIT_CODES = {
    Verdict.RUNNING: 0,
    Verdict.NEVER_STARTED: 0,
    Verdict.STOPPED_ON_REQUEST: 0,
    Verdict.STOPPED_IDLE: 0,
    Verdict.STOPPED: 1,
    Verdict.UNREADABLE: 2,
    Verdict.DEFERRED: 0,
}


def add_watch_options(parser: argparse.ArgumentParser) -> None:
    parser.epilog = (
        "Tells the owner's phone through Pushover, once per stopped loop, when the loop's "
        "heartbeat shows it died or hung; a loop stopped on request or for want of work is not "
        "announced. "
        "PUSHOVER_API_TOKEN and PUSHOVER_USER_KEY select the channel and "
        "RELAY_DASHBOARD_URL is the address its link opens. Without a channel it only says so. "
        "With --once the exit status is 0 for running, stopped on request or idle, or never started, "
        "1 for stopped, 2 for unreadable; an interrupt exits 130."
    )
    parser.add_argument("--once", action="store_true", help="judge the heartbeat once, then exit")
    parser.add_argument(
        "--interval",
        type=seconds,
        default=DEFAULT_INTERVAL,
        metavar="SECONDS",
        help="the time between judgements (default: %(default)s)",
    )


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def watch(args: argparse.Namespace) -> int:
    """Judge the heartbeat once, or on every interval until stopped; returns the exit code.

    An interrupt that gets past the first signal ends it with 130 and no traceback.
    """
    try:
        return _watch(args)
    except KeyboardInterrupt:
        return INTERRUPTED


def _watch(args: argparse.Namespace) -> int:
    dashboard = os.environ.get(DASHBOARD_VARIABLE)
    if dashboard:
        join_link(dashboard, "/")
    channel = pushover_from_environment(os.environ)
    backend = open_backend(args.store)
    stopped = threading.Event()
    watcher = Watcher(
        backend.scratch.root,
        backend.outbox,
        channel,
        clock=lambda: datetime.now(UTC),
        monotonic=time.monotonic,
        interval=args.interval,
        say=_say,
        settle=not args.once,
    )
    if args.once:
        found = watcher.check()
        _report(found, channel is None)
        return EXIT_CODES[found.verdict]
    previous: Verdict | None = None
    with stopping(stopped):
        while not stopped.is_set():
            try:
                found = watcher.check()
            except Exception as error:
                _say(f"watch: a pass failed ({type(error).__name__})")
            else:
                if found.verdict is not previous:
                    _report(found, channel is None)
                previous = found.verdict
            stopped.wait(args.interval)
    return 0


def _report(found: Finding, quiet: bool) -> None:
    unsent = "; no channel is configured, so nothing was sent"
    _say(f"{found}{unsent if quiet and found.verdict is Verdict.STOPPED else ''}")
