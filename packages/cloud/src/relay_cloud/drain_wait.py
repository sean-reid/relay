"""Waiting for the worker machine to stop after its release has been set, so the rest of an update
can move the API with no worker running the old release."""

import time
from collections.abc import Callable

from relay_cloud import worker_release
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError

WAIT_SECONDS = 3 * 3600.0
POLL_SECONDS = 30.0
SAY_SECONDS = 600.0
ENDED = ("stopped", "terminated", "shutting-down")


def wait_for_stop(
    connection: Connection,
    instance: str,
    say: Callable[[str], None],
    *,
    seconds: float = WAIT_SECONDS,
    poll: float = POLL_SECONDS,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> bool:
    """True once the machine is stopped or gone, False when `seconds` pass first. The machine is
    asked every `poll` seconds, and a line says where it stands every ten minutes. A read that
    fails is said and tried again."""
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
            return True
        now = monotonic()
        if now - started >= seconds:
            return False
        if now - said >= SAY_SECONDS:
            said = now
            minutes = int((now - started) // 60)
            say(
                f"Still waiting: the worker machine is {state or 'not readable'} after {minutes} minutes."
            )
        sleep(min(poll, seconds - (now - started)))
