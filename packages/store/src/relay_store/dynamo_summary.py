"""Run summaries in the DynamoDB table: a put beside the run and a batched read."""

import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from relay_domain.summary import RunSummary
from relay_store.dynamo_io import UNKNOWN, batch_get, exists_write, pause, put_write, transact
from relay_store.dynamo_items import Item, run_pk, s
from relay_store.errors import StoreError, StoreUnavailableError, UnknownRunError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
else:
    DynamoDBClient = Any

SUMMARY_SK = "SUMMARY"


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


def _stored(item: Item) -> RunSummary | None:
    try:
        summary = RunSummary.model_validate_json(item["record"]["S"])
    except (KeyError, ValidationError):
        return None
    return summary if run_pk(summary.run_id) == item["pk"]["S"] else None
