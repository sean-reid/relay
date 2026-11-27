"""The publish request of a run in the DynamoDB table, item `PUBLISH` beside the RUN item.

Functions of `DynamoRecords`, which this module reaches into for its reads and transactions.
"""

import time
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from relay_domain.events import Actor
from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.dynamo_io import NOT_THERE, condition_write, pause
from relay_store.dynamo_items import Item, n, run_pk, s
from relay_store.dynamo_items import dump as _dump
from relay_store.errors import StoreUnavailableError
from relay_store.publish_requests import Requested, decide, failure

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

    from relay_store.dynamo import DynamoRecords

SORT_KEY = "PUBLISH"
UNCHANGED = "#record = :held"


def get(db: "DynamoRecords", run_id: str, deadline: float) -> PublishRequest | None:
    item = db._get(run_pk(run_id), SORT_KEY, deadline)
    return None if item is None else PublishRequest.model_validate_json(item["record"]["S"])


def request(db: "DynamoRecords", run: RunRecord, actor: Actor, at: datetime) -> Requested:
    """The decision and the write are one transaction: the RUN item must still be at the version
    and state the decision read, and the request item must still be what it read."""
    deadline = db._deadline()
    token = uuid4().hex
    turn = 0
    while True:
        stored = db._run(run.run_id, deadline)
        held = get(db, run.run_id, deadline)
        requested = decide(stored, run, held, actor, at)
        if not requested.created:
            return requested
        item = _item(requested.request, token)
        writes = [
            condition_write(
                db.table_name,
                run_pk(run.run_id),
                "RUN",
                "#version = :version AND #state = :state",
                {":version": n(run.version), ":state": s(RunState.PUBLISHING.value)},
            ),
            _replacing(db, item, held),
        ]
        failed = db._transact(writes, deadline)
        if not failed:
            return requested
        if _landed(db, run.run_id, token, deadline, turn):
            return requested
        turn += 1


def fail(db: "DynamoRecords", seen: PublishRequest, problem: str, at: datetime) -> PublishRequest:
    deadline = db._deadline()
    token = uuid4().hex
    turn = 0
    db._run(seen.run_id, deadline)
    while True:
        held = get(db, seen.run_id, deadline)
        failed_request = failure(held, seen, problem, at)
        if failed_request == held:
            return failed_request
        writes = [db._run_exists(seen.run_id), _replacing(db, _item(failed_request, token), held)]
        failed = db._transact(writes, deadline)
        if not failed:
            return failed_request
        if _landed(db, seen.run_id, token, deadline, turn):
            return failed_request
        turn += 1


def _item(record: PublishRequest, token: str) -> Item:
    return {
        "pk": s(run_pk(record.run_id)),
        "sk": s(SORT_KEY),
        "record": s(_dump(record)),
        "token": s(token),
    }


def _replacing(
    db: "DynamoRecords", item: Item, held: PublishRequest | None
) -> "TransactWriteItemTypeDef":
    if held is None:
        return db._put(item, NOT_THERE)
    return db._put(item, UNCHANGED, {":held": s(_dump(held))})


def _landed(db: "DynamoRecords", run_id: str, token: str, deadline: float, turn: int) -> bool:
    """True when this call's own write is stored. Otherwise wait for the next try, or give up."""
    if db._token(run_pk(run_id), SORT_KEY, deadline) == token:
        return True
    if time.monotonic() >= deadline:
        raise StoreUnavailableError(
            f"the publish request of {run_id} was not confirmed; it may have been written"
        )
    pause(turn)
    return False
