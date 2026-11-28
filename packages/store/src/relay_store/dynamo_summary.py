"""Run summaries in the DynamoDB table: a put beside the run, and a chunked batch read."""

import time
from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from relay_domain.summary import RunSummary
from relay_store.dynamo_io import UNKNOWN, exists_write, pause, put_write, read, transact
from relay_store.dynamo_items import Item, run_pk, s
from relay_store.errors import StoreError, StoreUnavailableError, UnknownRunError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
else:
    DynamoDBClient = Any

SUMMARY_SK = "SUMMARY"
BATCH_LIMIT = 100


def save(client: DynamoDBClient, table: str, summary: RunSummary, deadline: float) -> None:
    """Write the summary of a run that exists, replacing the last. Retried until the deadline."""
    item: Item = {
        "pk": s(run_pk(summary.run_id)),
        "sk": s(SUMMARY_SK),
        "record": s(summary.model_dump_json()),
    }
    writes = [exists_write(table, run_pk(summary.run_id), "RUN"), put_write(table, item)]
    turn = 0
    while True:
        failed = transact(client, writes, deadline)
        if UNKNOWN not in failed:
            break
        if time.monotonic() >= deadline:
            raise StoreUnavailableError(f"the summary of {summary.run_id} may have been written")
        pause(turn)
        turn += 1
    if failed and failed[0] == "ConditionalCheckFailed":
        raise UnknownRunError(f"no run {summary.run_id}")
    if failed:
        raise StoreError(f"the summary of {summary.run_id} could not be written: {failed}")


def load(
    client: DynamoDBClient, table: str, run_ids: Sequence[str], deadline: float
) -> dict[str, RunSummary]:
    """The summaries the runs have, read in batches of at most 100 keys.

    Keys the table returns unprocessed are asked for again until the deadline. A stored
    summary that no longer validates counts as missing.
    """
    found: dict[str, RunSummary] = {}
    for item in batch_get(client, table, run_ids, SUMMARY_SK, deadline):
        summary = _stored(item)
        if summary is not None:
            found[summary.run_id] = summary
    return found


def batch_get(
    client: DynamoDBClient, table: str, run_ids: Sequence[str], sk: str, deadline: float
) -> Iterator[Item]:
    """The items at `sk` of each run, read in batches of at most 100 keys."""
    unique = list(dict.fromkeys(run_ids))
    for start in range(0, len(unique), BATCH_LIMIT):
        pending: Any = [
            {"pk": s(run_pk(run_id)), "sk": s(sk)} for run_id in unique[start : start + BATCH_LIMIT]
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


def _stored(item: Item) -> RunSummary | None:
    try:
        summary = RunSummary.model_validate_json(item["record"]["S"])
    except (KeyError, ValidationError):
        return None
    return summary if run_pk(summary.run_id) == item["pk"]["S"] else None
