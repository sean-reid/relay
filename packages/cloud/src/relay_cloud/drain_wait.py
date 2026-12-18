"""Waiting for the worker to be off the old release after its release has been set, so the rest of
an update can move the API with no worker running the old release."""

import time
from collections.abc import Callable

from relay_cloud import beat, worker_release
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError

WAIT_SECONDS = 3 * 3600.0
POLL_SECONDS = 30.0
SAY_SECONDS = 600.0
ENDED = ("stopped", "terminated", "shutting-down")
STOPPED = "stopped"
RESTARTED = "restarted"


def on_release(connection: Connection, table: str, instance: str, release: str) -> bool:
    """Whether the machine is running, its loop is beating, and the loop named this machine and
    `release` as what it runs since the machine started; what cannot be read says no."""
    try:
        seen = beat.look(connection, table, instance)
    except CloudError:
        return False
    launched = seen.launched
    fresh = seen.beat is not None and (launched is None or seen.beat >= launched)
    began = seen.release_at is not None and (launched is None or seen.release_at >= launched)
    return (
        seen.state == "running"
        and fresh
        and began
        and not seen.stopped
        and seen.release == release
        and seen.release_host == instance
    )


def wait_for_stop(
    connection: Connection,
    instance: str,
    say: Callable[[str], None],
    *,
    table: str | None = None,
    release: str | None = None,
    seconds: float = WAIT_SECONDS,
    poll: float = POLL_SECONDS,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> str | None:
    """`STOPPED` once the machine is stopped or gone, or `RESTARTED` once it is running and its
    loop beats on `release`, which is what a worker that restarted on the same machine does. None
    when `seconds` pass first. The machine is asked every `poll` seconds, and a line says where it
    stands every ten minutes. A read that fails is said and tried again."""
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    started = monotonic()
    said = started
    while True:
        try:
            state = worker_release.machine_state(connection, instance)
        except CloudError as error:
            state = None
            say(f"{error} I will keep trying while I wait.")
        if state in ENDED:
            return STOPPED
        if (
            state == "running"
            and table is not None
            and release is not None
            and on_release(connection, table, instance, release)
        ):
            return RESTARTED
        now = monotonic()
        if now - started >= seconds:
            return None
        if now - said >= SAY_SECONDS:
            said = now
            minutes = int((now - started) // 60)
            say(
                f"Still waiting: the worker machine is {state or 'not readable'} after {minutes} minutes."
            )
        sleep(min(poll, seconds - (now - started)))
