"""Waiting for the worker's first beat: the record the loop writes to the store once a minute."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.errors import StoreError

WAIT_SECONDS = 60 * 60
POLL_SECONDS = 15
REPORT_SECONDS = 5 * 60
READ_FAILURE_SECONDS = 5 * 60
ENDED = ("stopped", "terminated")
CLEAN_STATUS = (0, 10, 130)
STATUS_MEANING = {
    1: "it could not write its own sleep record",
    3: "the gateway stopped serving",
    4: "another loop took over the store's loop lock",
    5: "its loop lock expired without a confirmed renewal",
    11: "another loop already held the store's loop lock when it started",
    12: "the lifecycle record could not be cleared at its start",
}
EXPIRED = {
    "ExpiredToken",
    "ExpiredTokenException",
    "RequestExpired",
    "UnrecognizedClientException",
    "InvalidClientTokenId",
    "AuthFailure",
}


class ReadError(CloudError):
    """The machine or the record could not be read; `expired` says the credentials ran out."""

    def __init__(self, message: str, *, expired: bool = False) -> None:
        super().__init__(message)
        self.expired = expired


@dataclass(frozen=True)
class Seen:
    state: str
    launched: datetime | None
    beat: datetime | None
    slept: datetime | None = None
    status: int | None = None
    stopped: bool = False
    release: str | None = None
    release_host: str | None = None
    release_at: datetime | None = None

    @property
    def last(self) -> datetime | None:
        """The newest sign of the loop since the machine last started: a beat, or the sleep it
        wrote before powering the machine off."""
        signs = [t for t in (self.beat, self.slept) if t is not None]
        found = max(signs, default=None)
        if found is None or (self.launched is not None and found < self.launched):
            return None
        return found


def problem(seen: Seen, connection: Connection, instance_id: str) -> str | None:
    """What went wrong when the newest sign of the loop since the machine started is a sleep it
    wrote after a failed exit, None otherwise."""
    last = seen.last
    if last is None or seen.slept != last or seen.status in (None, *CLEAN_STATUS):
        return None
    if seen.beat is not None and seen.beat > last:
        return None
    meaning = STATUS_MEANING.get(seen.status, "see the boot log")
    return (
        f"The worker machine {instance_id} ran, but its loop stopped at {last:%Y-%m-%d %H:%M} UTC "
        f"with exit status {seen.status} ({meaning}), so it is not running. The boot log may "
        f"say more:\n  {_console(connection, instance_id)}\n"
        "Once you have fixed the cause, start the machine, and run me again to look again."
    )


def look(connection: Connection, table: str, instance_id: str) -> Seen:
    ec2 = connection.client("ec2")
    try:
        found = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]
        records = DynamoRecords(table, connection.client("dynamodb"))
        lifecycle = DynamoLifecycle(records)
        record = lifecycle.read()
        running = lifecycle.running_release()
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code"))
        if code in EXPIRED:
            raise ReadError(
                "Your AWS sign-in has expired. The machine carries on without me. Sign in again, "
                "for example with `aws sso login`, and run me again to look again.",
                expired=True,
            ) from None
        raise ReadError(f"AWS answered {code} when I read the worker. I will try again.") from None
    except (BotoCoreError, IndexError, KeyError, StoreError):
        raise ReadError("I couldn't read the worker machine or the beat record.") from None
    beat = record.beat if record is not None else None
    sleep = record.sleep if record is not None else None
    return Seen(
        found["State"]["Name"],
        found.get("LaunchTime"),
        beat.at if beat else None,
        sleep.slept_at if sleep else None,
        sleep.status if sleep else None,
        bool(beat and beat.stopped),
        running.release if running else None,
        running.host if running else None,
        running.at if running else None,
    )


def _flags(connection: Connection) -> str:
    profile = f" --profile {connection.profile}" if connection.profile else ""
    return f"{profile} --region {connection.region}"


def _console(connection: Connection, instance_id: str) -> str:
    return (
        f"aws ec2 get-console-output --instance-id {instance_id} --latest --output text"
        f"{_flags(connection)}"
    )


def _stopped(connection: Connection, instance_id: str) -> CloudError:
    return CloudError(
        f"The worker machine {instance_id} is stopped and has not beaten since it last started. "
        "Either its setup failed and powered it off 45 minutes after it started, or the setup "
        "finished and the worker never came up, and the failsafe powered it off. I can't tell "
        "which from here. The boot log ends with the setup's output:\n"
        f"  {_console(connection, instance_id)}\n"
        "Once you have fixed the cause, start the machine and the setup runs again by itself "
        "if it had not finished:\n"
        f"  aws ec2 start-instances --instance-ids {instance_id}{_flags(connection)}\n"
        "Then run me again and I'll look for the first beat."
    )


def _terminated(instance_id: str, volume_id: str | None) -> CloudError:
    where = f" Its data volume {volume_id} is still there." if volume_id else ""
    return CloudError(
        f"The worker machine {instance_id} was terminated, and a terminated machine can't be "
        f"started.{where} Replacing a worker is not something I do yet, so I changed nothing."
    )


def _silent(connection: Connection, instance_id: str, minutes: int) -> CloudError:
    return CloudError(
        f"The worker machine {instance_id} is running but has not beaten in {minutes} minutes. "
        "I stopped waiting; I did not stop the machine. I can't tell from here whether its "
        "setup is still going or has finished and the worker did not start. A setup that has "
        "not finished powers the machine off 45 minutes after that attempt began and runs "
        "again when the machine next starts; a finished one leaves the worker's failsafe, "
        "which powers the machine off once the worker has been down for 30 minutes. The boot "
        f"log may say which:\n  {_console(connection, instance_id)}\n"
        "Run me again to look again."
    )


def wait(
    connection: Connection,
    table: str,
    instance_id: str,
    say: Callable[[str], None],
    *,
    volume_id: str | None = None,
    seconds: float = WAIT_SECONDS,
    poll: float = POLL_SECONDS,
    tolerate: float = READ_FAILURE_SECONDS,
    sleep: Callable[[float], Any] = time.sleep,
) -> datetime:
    """The time of the first sign of the loop since the machine started. Raises CloudError when
    the machine ended without one, when `seconds` passed, or when reads kept failing."""
    started = time.monotonic()
    said, last, failing = "", started, None
    while True:
        try:
            seen = look(connection, table, instance_id)
            failing = None
        except ReadError as error:
            if error.expired:
                raise
            failing = failing or time.monotonic()
            if time.monotonic() - failing >= tolerate:
                raise CloudError(
                    f"{error} It kept failing for {int(tolerate // 60)} minutes, so I stopped. "
                    "The machine carries on without me. Run me again to look again."
                ) from None
            sleep(min(poll, 5))
            continue
        if seen.last is not None:
            failure = problem(seen, connection, instance_id)
            if failure:
                raise CloudError(failure)
            return seen.last
        waited = time.monotonic() - started
        if seen.state == "terminated":
            raise _terminated(instance_id, volume_id)
        if seen.state == "stopped":
            raise _stopped(connection, instance_id)
        if waited >= seconds:
            raise _silent(connection, instance_id, int(seconds // 60))
        if seen.state != said or time.monotonic() - last >= REPORT_SECONDS:
            said, last = seen.state, time.monotonic()
            say(f"  the machine is {seen.state}; no beat yet ({int(waited // 60)} minutes)")
        sleep(min(poll, max(seconds - waited, 0.1)))
