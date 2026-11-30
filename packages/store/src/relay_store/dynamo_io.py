"""The DynamoDB calls `DynamoRecords` repeats: transactions, reads, backoff, and write items."""

import random
import time
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError, HTTPClientError, SSLError
from botocore.exceptions import ConnectionError as BotoConnectionError

from relay_store.dynamo_items import Item, names, require_fits, run_pk, s
from relay_store.errors import StoreError, StoreUnavailableError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef
else:
    DynamoDBClient = Any
    TransactWriteItemTypeDef = dict[str, Any]

UNKNOWN = "Unknown"
BATCH_LIMIT = 100
NOT_THERE = "attribute_not_exists(#pk)"
PAUSE_CAP_SECONDS = 0.5
RETRY_CANCELLATIONS = {"TransactionConflict", "ThrottlingError", "ProvisionedThroughputExceeded"}
RETRY_ERRORS = {
    "ThrottlingException",
    "ThrottlingError",
    "ProvisionedThroughputExceededException",
    "RequestLimitExceeded",
    "TransactionInProgressException",
    "InternalServerError",
    "ServiceUnavailable",
}
_NETWORK = (BotoConnectionError, HTTPClientError)


def pause(turn: int) -> None:
    time.sleep(random.uniform(0, min(PAUSE_CAP_SECONDS, 0.02 * 2**turn)))


def retryable(error: ClientError) -> bool:
    status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
    return error.response["Error"]["Code"] in RETRY_ERRORS or (status >= 500 and status != 501)


def put_write(
    table: str, item: Item, condition: str | None = None, values: Item | None = None
) -> TransactWriteItemTypeDef:
    require_fits(item)
    put: dict[str, Any] = {"TableName": table, "Item": item}
    if condition:
        put["ConditionExpression"] = condition
        put["ExpressionAttributeNames"] = names(condition)
    if values:
        put["ExpressionAttributeValues"] = values
    return {"Put": put}  # type: ignore[typeddict-item]


def exists_write(table: str, pk: str, sk: str) -> TransactWriteItemTypeDef:
    return {
        "ConditionCheck": {
            "TableName": table,
            "Key": {"pk": s(pk), "sk": s(sk)},
            "ConditionExpression": "attribute_exists(#pk)",
            "ExpressionAttributeNames": {"#pk": "pk"},
        }
    }


def condition_write(
    table: str, pk: str, sk: str, condition: str, values: Item
) -> TransactWriteItemTypeDef:
    """A check that the item at `pk`, `sk` meets `condition`, written nowhere."""
    return {
        "ConditionCheck": {
            "TableName": table,
            "Key": {"pk": s(pk), "sk": s(sk)},
            "ConditionExpression": condition,
            "ExpressionAttributeNames": names(condition),
            "ExpressionAttributeValues": values,
        }
    }


def transact(
    client: DynamoDBClient, writes: list[TransactWriteItemTypeDef], deadline: float
) -> tuple[str, ...]:
    """Write all or nothing. Returns each item's cancellation code, empty on success.

    Contention, throttling, and server errors are retried with backoff until the deadline. A
    refused condition is returned. A reply that never came, or a deadline that ran out, returns
    the code `Unknown`, because the write may have landed. Anything else is a `StoreError`.
    """
    turn = 0
    while True:
        try:
            client.transact_write_items(TransactItems=writes)
        except SSLError as error:
            raise StoreError("the table's certificate was refused") from error
        except _NETWORK:
            return (UNKNOWN,)
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code == "TransactionCanceledException":
                codes = tuple(
                    reason.get("Code", "None")
                    for reason in error.response.get("CancellationReasons", [])
                )
                if "ConditionalCheckFailed" in codes:
                    return codes
                if not set(codes) <= RETRY_CANCELLATIONS | {"None"}:
                    raise StoreError(f"the table cancelled a transaction: {codes}") from error
            elif not retryable(error):
                message = error.response["Error"].get("Message", "")
                raise StoreError(f"the table refused a transaction: {code} {message}") from error
        else:
            return ()
        if time.monotonic() >= deadline:
            return (UNKNOWN,)
        pause(turn)
        turn += 1


def read[T](deadline: float, call: Callable[[], T]) -> T:
    """Run one read, retrying throttling and server errors until the deadline."""
    turn = 0
    while True:
        try:
            return call()
        except SSLError as error:
            raise StoreError("the table's certificate was refused") from error
        except _NETWORK as error:
            raise StoreUnavailableError(f"the table could not be read: {error}") from error
        except ClientError as error:
            if not retryable(error):
                code = error.response["Error"]["Code"]
                message = error.response["Error"].get("Message", "")
                raise StoreError(f"the table could not be read: {code} {message}") from error
        if time.monotonic() >= deadline:
            raise StoreUnavailableError("the table kept throttling a read")
        pause(turn)
        turn += 1


def batch_get(
    client: DynamoDBClient, table: str, run_ids: Sequence[str], sk: str, deadline: float
) -> Iterator[Item]:
    """The items at `sk` of each run, read in batches of at most 100 keys."""
    return batch_get_keys(client, table, [(run_pk(run_id), sk) for run_id in run_ids], deadline)


def batch_get_keys(
    client: DynamoDBClient, table: str, keys: Sequence[tuple[str, str]], deadline: float
) -> Iterator[Item]:
    """The items at each `pk`, `sk` pair that exist, read in batches of at most 100 keys."""
    unique = list(dict.fromkeys(keys))
    for start in range(0, len(unique), BATCH_LIMIT):
        pending: Any = [
            {"pk": s(pk), "sk": s(sk)} for pk, sk in unique[start : start + BATCH_LIMIT]
        ]
        turn = 0
        while pending:
            request = {table: {"Keys": pending, "ConsistentRead": True}}
            response: Any = read(
                deadline,
                lambda request=request: client.batch_get_item(RequestItems=request),  # type: ignore[misc]
            )
            yield from response.get("Responses", {}).get(table, [])
            pending = response.get("UnprocessedKeys", {}).get(table, {}).get("Keys", [])
            if pending:
                if time.monotonic() >= deadline:
                    raise StoreUnavailableError("the table left items unread")
                pause(turn)
                turn += 1
