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

    @property
    def last(self) -> datetime | None:
        """The newest sign of the loop since the machine last started: a beat, or the sleep it
        wrote before powering the machine off."""
        signs = [t for t in (self.beat, self.slept) if t is not None]
        found = max(signs, default=None)
        if found is None or (self.launched is not None and found < self.launched):
            return None
        return found


def look(connection: Connection, table: str, instance_id: str) -> Seen:
    ec2 = connection.client("ec2")
    try:
        found = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]
        records = DynamoRecords(table, connection.client("dynamodb"))
        record = DynamoLifecycle(records).read()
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
        "I stopped waiting; I did not stop the machine. Its setup finished, since it would "
        "otherwise have powered itself off at 45 minutes, so the worker's own failsafe powers "
        "it off once the worker has been down for 30 minutes. The boot log may say why it is "
        f"not beating:\n  {_console(connection, instance_id)}\n"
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
