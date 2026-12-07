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
GONE = ("stopping", "stopped", "shutting-down", "terminated")


@dataclass(frozen=True)
class Seen:
    state: str
    launched: datetime | None
    beat: datetime | None

    @property
    def beaten(self) -> bool:
        """A beat written since the machine last started."""
        return self.beat is not None and (self.launched is None or self.beat >= self.launched)


def look(connection: Connection, table: str, instance_id: str) -> Seen:
    ec2 = connection.client("ec2")
    try:
        found = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]
        records = DynamoRecords(table, connection.client("dynamodb"))
        record = DynamoLifecycle(records).read()
    except (ClientError, BotoCoreError, IndexError, KeyError, StoreError):
        raise CloudError(
            "I couldn't read the worker machine or the beat record. Run me again to look again."
        ) from None
    beat = record.beat if record is not None else None
    return Seen(found["State"]["Name"], found.get("LaunchTime"), beat.at if beat else None)


def _flags(connection: Connection) -> str:
    profile = f" --profile {connection.profile}" if connection.profile else ""
    return f"{profile} --region {connection.region}"


def _console(connection: Connection, instance_id: str) -> str:
    return (
        f"aws ec2 get-console-output --instance-id {instance_id} --latest --output text"
        f"{_flags(connection)}"
    )


def _failed_boot(
    connection: Connection, instance_id: str, state: str, volume_id: str | None
) -> CloudError:
    flags = _flags(connection)
    return CloudError(
        f"The worker machine {instance_id} is {state} and has never beaten, so its first boot "
        "did not finish. The setup powers the machine off 45 minutes after it starts if it has "
        "not finished, which is what stopped it, so only its disks bill now. To see why, read "
        f"its boot log, which ends with the setup's output:\n  {_console(connection, instance_id)}\n"
        "Starting the machine again does not retry the setup, which runs only on a first boot. "
        "Once you know the cause, start it and run the setup by hand:\n"
        f"  aws ec2 start-instances --instance-ids {instance_id}{flags}\n"
        f"  aws ssm start-session --target {instance_id}{flags}\n"
        f"  sudo RELAY_DATA_VOLUME_ID={volume_id or 'VOLUME_ID'} "
        "/var/lib/relay/src/infra/worker/bootstrap.sh\n"
        "Nothing powers the machine off until that setup has finished, so do not leave it "
        "running. Do not submit work before then: the lifecycle function would start the "
        "machine. Then run me again and I'll look for the first beat."
    )


def _silent(connection: Connection, instance_id: str, minutes: int) -> CloudError:
    return CloudError(
        f"The worker machine {instance_id} is running but has not beaten in {minutes} minutes. "
        "I stopped waiting; I did not stop the machine. Its setup finished, since it would "
        "otherwise have powered itself off at 45 minutes, so the worker's own failsafe powers "
        "it off once the worker has been down for 30 minutes. To see why it is not beating, "
        "open a session and read the units' logs:\n"
        f"  aws ssm start-session --target {instance_id}{_flags(connection)}\n"
        "  sudo journalctl -u relay-fetch-secrets -u relay-worker -u relay-beat\n"
        f"or read the boot log:\n  {_console(connection, instance_id)}\n"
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
    sleep: Callable[[float], Any] = time.sleep,
) -> datetime:
    """The time of the first beat. Raises CloudError when the boot failed or `seconds` passed."""
    started = time.monotonic()
    said, last = "", started
    while True:
        seen = look(connection, table, instance_id)
        if seen.beat is not None and (seen.beaten or seen.state in GONE):
            return seen.beat
        waited = time.monotonic() - started
        if seen.state in GONE:
            raise _failed_boot(connection, instance_id, seen.state, volume_id)
        if waited >= seconds:
            raise _silent(connection, instance_id, int(seconds // 60))
        if seen.state != said or time.monotonic() - last >= REPORT_SECONDS:
            said, last = seen.state, time.monotonic()
            say(f"  the machine is {seen.state}; no beat yet ({int(waited // 60)} minutes)")
        sleep(min(poll, max(seconds - waited, 0.1)))
