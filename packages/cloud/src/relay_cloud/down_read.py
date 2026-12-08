"""What the confirmation screen counts, read without cost: a bounded look at the run history, the
files in the data buckets, the users, and whether the worker is awake. A count that hits its limit
is "more than" that, never a full read of a large install."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.aws import Connection
from relay_cloud.inventory import Inventory
from relay_cloud.settings import KEY
from relay_store.dynamo_items import INDEX_NAME, INDEX_PARTITION

RUN_LIMIT = 1000
FILE_LIMIT = 1000
DATA_BUCKETS = ("inputs", "evidence", "reports")
AWAKE = ("pending", "running")


@dataclass(frozen=True)
class Count:
    """A number read within a limit: `more` says there is more than the number."""

    number: int
    more: bool = False


@dataclass(frozen=True)
class History:
    runs: Count | None
    files: Count | None
    size: Count | None


def _why(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "an AWS error")
    return type(error).__name__


def runs(ddb: Any, table: str) -> Count | None:
    """The runs the index lists, up to RUN_LIMIT, in one query that returns a count only."""
    try:
        found = ddb.query(
            TableName=table,
            IndexName=INDEX_NAME,
            KeyConditionExpression="gsi1pk = :p",
            ExpressionAttributeValues={":p": {"S": INDEX_PARTITION}},
            Select="COUNT",
            Limit=RUN_LIMIT + 1,
        )
    except (ClientError, BotoCoreError):
        return None
    number = int(found["Count"])
    return Count(min(number, RUN_LIMIT), number > RUN_LIMIT or "LastEvaluatedKey" in found)


def files(s3: Any, names: list[str], account: str) -> tuple[Count, Count] | None:
    """The files and bytes in the buckets, from the first FILE_LIMIT keys of each. A bucket that is
    gone has none."""
    number = size = 0
    more = False
    for name in names:
        try:
            page = s3.list_objects_v2(Bucket=name, MaxKeys=FILE_LIMIT, ExpectedBucketOwner=account)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "NoSuchBucket":
                continue
            return None
        except BotoCoreError:
            return None
        listed = page.get("Contents", [])
        number += len(listed)
        size += sum(int(item["Size"]) for item in listed)
        more = more or bool(page.get("IsTruncated"))
    return Count(number, more), Count(size, more)


def history(connection: Connection, inventory: Inventory, account: str) -> History:
    table = inventory.attribute("aws_dynamodb_table", "main", "name")
    buckets = [r.id for r in inventory.of("aws_s3_bucket") if r.index in DATA_BUCKETS and r.id]
    counted = files(connection.client("s3"), buckets, account) if buckets else (Count(0), Count(0))
    return History(
        runs=runs(connection.client("dynamodb"), table) if table else Count(0),
        files=counted[0] if counted else None,
        size=counted[1] if counted else None,
    )


def users(cognito: Any, inventory: Inventory) -> int | None:
    pool = inventory.of("aws_cognito_user_pool")
    if not pool:
        return 0
    try:
        found = cognito.describe_user_pool(UserPoolId=pool[0].id)["UserPool"]
        return int(found["EstimatedNumberOfUsers"])
    except (ClientError, BotoCoreError, KeyError):
        return None


def awake(ec2: Any, inventory: Inventory) -> bool | None:
    """Whether the worker machine is starting or running; None when that could not be read."""
    machine = inventory.one("aws_instance", "worker")
    if machine is None or not machine.id:
        return False
    try:
        found = ec2.describe_instances(InstanceIds=[machine.id])["Reservations"]
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "InvalidInstanceID.NotFound":
            return False
        return None
    except BotoCoreError:
        return None
    states = [i["State"]["Name"] for r in found for i in r["Instances"]]
    return any(state in AWAKE for state in states)


def set_up_on(s3: Any, bucket: str, account: str) -> datetime | None:
    """When the settings were first written, which is when `up` first set the install up."""
    try:
        found = s3.list_object_versions(Bucket=bucket, Prefix=KEY, ExpectedBucketOwner=account)
    except (ClientError, BotoCoreError):
        return None
    times = [v["LastModified"] for v in found.get("Versions", []) if v["Key"] == KEY]
    return min(times) if times else None
