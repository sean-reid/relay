"""The live records of a run in the DynamoDB table, items `LIVE#<task>` beside the RUN item.

A plain put, which is all the worker's role is asked for: nothing deletes them.
"""

from typing import TYPE_CHECKING

from relay_domain.hints import Hint
from relay_domain.progress import LiveStatus
from relay_store import dynamo_hints
from relay_store.dynamo_items import run_pk, s

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

PREFIX = "LIVE#"


def save(db: "DynamoRecords", status: LiveStatus) -> None:
    db.client.put_item(
        TableName=db.table_name,
        Item={
            "pk": s(run_pk(status.run_id)),
            "sk": s(f"{PREFIX}{status.task_id}"),
            "record": s(status.model_dump_json()),
        },
    )


def with_hints(db: "DynamoRecords", run_id: str) -> tuple[tuple[Hint, ...], tuple[LiveStatus, ...]]:
    """One query for both: no other sort key of a run falls between theirs."""
    items = list(db._query(run_id, dynamo_hints.PREFIX, db._deadline(), through=PREFIX))
    hints = dynamo_hints.loaded(i for i in items if i["sk"]["S"].startswith(dynamo_hints.PREFIX))
    live: list[LiveStatus] = []
    for item in items:
        if not item["sk"]["S"].startswith(PREFIX):
            continue
        try:
            live.append(LiveStatus.model_validate_json(item["record"]["S"]))
        except (KeyError, ValueError):
            continue
    return hints, tuple(live)
