"""The paid asks of one owner on one UTC day in the DynamoDB table, item `ASKS#<owner>` / `<day>`.

`calls` is raised by a conditional update, so two asks at once cannot both take the last slot;
`cost_nanos` is added beside it. The items carry no index attribute, so run listing never sees
them.
"""

from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

from relay_store.dynamo_io import read
from relay_store.dynamo_items import Item, n, s
from relay_store.errors import StoreError

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

PREFIX = "ASKS#"


def _key(owner: str, day: str) -> Item:
    return {"pk": s(f"{PREFIX}{owner}"), "sk": s(day)}


def take(db: "DynamoRecords", owner: str, day: str, limit: int) -> int | None:
    if limit <= 0:
        return None

    def call() -> int | None:
        try:
            reply = db.client.update_item(
                TableName=db.table_name,
                Key=_key(owner, day),
                UpdateExpression="ADD #calls :one",
                ConditionExpression="attribute_not_exists(#calls) OR #calls < :limit",
                ExpressionAttributeNames={"#calls": "calls"},
                ExpressionAttributeValues={":one": n(1), ":limit": n(limit)},
                ReturnValues="UPDATED_NEW",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise
        try:
            return int(reply["Attributes"]["calls"]["N"])
        except (KeyError, ValueError) as error:
            raise StoreError(f"the ask count of {day} is damaged") from error

    return read(db._deadline(), call)


def add_cost(db: "DynamoRecords", owner: str, day: str, cost_nanos: int) -> None:
    read(
        db._deadline(),
        lambda: db.client.update_item(
            TableName=db.table_name,
            Key=_key(owner, day),
            UpdateExpression="ADD #cost :cost",
            ExpressionAttributeNames={"#cost": "cost_nanos"},
            ExpressionAttributeValues={":cost": n(cost_nanos)},
        ),
    )
