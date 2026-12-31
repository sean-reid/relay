"""The release the worker takes at its next start, and the one its loop last ran."""

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_domain.commandline import from_checkout
from relay_domain.lifecycle import Sleep
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.errors import StoreError

PARAMETER = "/relay/host/release"


def read(ssm: Any) -> str | None:
    try:
        return str(ssm.get_parameter(Name=PARAMETER)["Parameter"]["Value"])
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        raise CloudError(f"I couldn't read {PARAMETER}. I changed nothing. Run me again.") from None
    except BotoCoreError:
        raise CloudError(
            f"I couldn't reach Parameter Store to read {PARAMETER}. I changed nothing. "
            "Run me again."
        ) from None


def write(ssm: Any, release: str) -> None:
    """The machine takes this at its next start. SSM keeps the value it replaces in the
    parameter's history."""
    try:
        ssm.put_parameter(Name=PARAMETER, Value=release, Type="String", Overwrite=True)
    except (ClientError, BotoCoreError):
        raise CloudError(
            f"I couldn't write {PARAMETER}, so the worker still takes its old release at its "
            f"next start. Run `{from_checkout('cloud update')}` again."
        ) from None


def last_sleep(connection: Connection, table: str) -> Sleep | None:
    """The record the loop wrote when it last went to sleep, None when it never has."""
    try:
        record = DynamoLifecycle(DynamoRecords(table, connection.client("dynamodb"))).read()
    except (ClientError, BotoCoreError, StoreError):
        raise CloudError(
            "I couldn't read the worker's record to see which release it last ran. "
            f"Run `{from_checkout('cloud update')}` again to look again."
        ) from None
    return record.sleep if record is not None else None


def last_ran(connection: Connection, table: str) -> str | None:
    """The release the loop recorded when it last went to sleep, None when it never has."""
    sleep = last_sleep(connection, table)
    return sleep.release if sleep is not None else None


def machine_state(connection: Connection, instance_id: str) -> str:
    """The EC2 state of the worker machine: running, stopped, and the others. A machine EC2 no
    longer knows is `terminated`."""
    try:
        found = connection.client("ec2").describe_instances(InstanceIds=[instance_id])
        return str(found["Reservations"][0]["Instances"][0]["State"]["Name"])
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "InvalidInstanceID.NotFound":
            return "terminated"
        raise CloudError(
            f"I couldn't read whether the worker machine {instance_id} is running."
        ) from None
    except (BotoCoreError, IndexError, KeyError):
        raise CloudError(
            f"I couldn't read whether the worker machine {instance_id} is running."
        ) from None
