"""The run listing of the DynamoDB table, read from the index `gsi1`, newest first."""

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from relay_domain.runs import RunRecord
from relay_store.dynamo_io import batch_get, read
from relay_store.dynamo_items import CURSOR_FIELDS, INDEX_NAME, INDEX_PARTITION, Item, run_pk, s
from relay_store.errors import InvalidCursorError, StoreError
from relay_store.records import (
    RunPage,
    check_limit,
    decode_cursor,
    encode_cursor,
    sort_key_run_id,
)

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords


def runs(db: "DynamoRecords", limit: int, before: str | None) -> RunPage:
    items, cursor = index_page(db, INDEX_PARTITION, False, limit, before, _require_run_position)
    found: list[RunRecord] = []
    damaged: list[str] = []
    for item in items:
        try:
            found.append(RunRecord.model_validate_json(item["record"]["S"]))
        except (KeyError, ValueError):
            damaged.append(_run_id_of(item))
    return RunPage(runs=tuple(found), next=cursor, damaged=tuple(damaged))


def _run_id_of(item: Item) -> str:
    """The run an item belongs to, from its key; an item with no run key raises."""
    key = item["pk"]["S"]
    prefix = run_pk("")
    if not key.startswith(prefix):
        raise StoreError("a listed item names no run")
    return key.removeprefix(prefix)


def by_id(db: "DynamoRecords", run_ids: Sequence[str]) -> dict[str, RunRecord]:
    """The runs of the ids, in batches; an id with no run, or a run that does not load, is left out."""
    found: dict[str, RunRecord] = {}
    for item in batch_get(db.client, db.table_name, run_ids, "RUN", db._deadline()):
        try:
            record = RunRecord.model_validate_json(item["record"]["S"])
        except (KeyError, ValidationError):
            continue
        if run_pk(record.run_id) == item["pk"]["S"]:
            found[record.run_id] = record
    return found


def index_page(
    db: "DynamoRecords",
    partition: str,
    forward: bool,
    limit: int,
    before: str | None,
    require: Callable[[dict[str, str]], None],
) -> tuple[list[Item], str | None]:
    """`limit` items of one partition of the index, and the cursor for the page after."""
    check_limit(limit)
    deadline = db._deadline()
    start: Item | None = None
    if before is not None:
        position = decode_cursor(before, CURSOR_FIELDS)
        require(position)
        start = {name: s(value) for name, value in position.items()}
    found: list[Item] = []
    while len(found) <= limit:
        request: dict[str, Any] = {
            "TableName": db.table_name,
            "IndexName": INDEX_NAME,
            "KeyConditionExpression": "#p = :p",
            "ExpressionAttributeNames": {"#p": "gsi1pk"},
            "ExpressionAttributeValues": {":p": s(partition)},
            "ScanIndexForward": forward,
            "Limit": limit + 1 - len(found),
        }
        if start:
            request["ExclusiveStartKey"] = start
        response = read(deadline, lambda request=request: db.client.query(**request))  # type: ignore[misc]
        found.extend(response["Items"])
        start = response.get("LastEvaluatedKey")
        if not start:
            break
    page = found[:limit]
    cursor = None
    if len(found) > limit:
        cursor = encode_cursor({name: page[-1][name]["S"] for name in CURSOR_FIELDS})
    return page, cursor


def _require_run_position(position: dict[str, str]) -> None:
    run_id = position["pk"].removeprefix("RUN#")
    valid = (
        position["gsi1pk"] == INDEX_PARTITION
        and position["pk"].startswith("RUN#")
        and position["sk"] == "RUN"
        and sort_key_run_id(position["gsi1sk"]) == run_id
    )
    if not valid:
        raise InvalidCursorError("the cursor is not one this store gave out")
