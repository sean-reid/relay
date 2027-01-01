"""The live records of a run in the DynamoDB table, items `LIVE#<task>` beside the RUN item.

A plain put, which is all the worker's role is asked for: nothing deletes them.
"""

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from relay_domain.hints import Hint
from relay_domain.progress import UNDER_WAY, LiveStatus, LiveStep
from relay_store import dynamo_hints
from relay_store.dynamo_io import batch_get_keys
from relay_store.dynamo_items import Item, attempt_sk, run_pk, s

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
    return hints, loaded(i for i in items if i["sk"]["S"].startswith(PREFIX))


def loaded(items: Iterable[Item]) -> tuple[LiveStatus, ...]:
    """The live records among `items` that load."""
    live: list[LiveStatus] = []
    for item in items:
        try:
            live.append(LiveStatus.model_validate_json(item["record"]["S"]))
        except (KeyError, ValueError):
            continue
    return tuple(live)


def under_way(db: "DynamoRecords", run_ids: Sequence[str]) -> dict[str, tuple[LiveStatus, ...]]:
    """A query for each run, then one batched read of the attempts their records name."""
    deadline = db._deadline()
    said = {
        run_id: [
            status
            for status in loaded(db._query(run_id, PREFIX, deadline, known=True))
            if status.step is not LiveStep.FINISHED
        ]
        for run_id in run_ids
    }
    keys = [
        (run_pk(run_id), attempt_sk(status.task_id, status.attempt))
        for run_id, found in said.items()
        for status in found
    ]
    states = {
        (item["pk"]["S"], item["sk"]["S"]): item["state"]["S"]
        for item in batch_get_keys(db.client, db.table_name, keys, deadline)
    }
    return {
        run_id: tuple(
            status
            for status in found
            if states.get((run_pk(run_id), attempt_sk(status.task_id, status.attempt))) in UNDER_WAY
        )
        for run_id, found in said.items()
    }
