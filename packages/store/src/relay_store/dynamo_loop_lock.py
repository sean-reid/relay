"""The loop lock in the DynamoDB table.

The lock is the item `LOOP_LOCK` under the partition key `STORE`. It carries no index
attribute, and no query reads it, so run listing and every run's own queries never see it. The
item holds the record as JSON beside its `version` and the `token` of the write that stored
it. A change is one transaction, compare-and-set on the token of the write it replaces or on
the item's absence, because the version restarts after a release; a reply lost on the way is
told from a conflict by the token. Expiry is the record's
`expires_at` against the caller's clock. The item carries no TTL attribute, because the table
has none configured.
"""

import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from relay_store.dynamo_io import NOT_THERE, pause
from relay_store.dynamo_items import Item, n, names, s
from relay_store.errors import DamagedLoopLockError, StoreUnavailableError
from relay_store.loop_lock import Held, Holder
from relay_store.loop_lock_rules import decide

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

    from relay_store.dynamo import DynamoRecords

PARTITION = "STORE"
SORT_KEY = "LOOP_LOCK"
HELD = "#token = :token"


class DynamoLoopLock:
    def __init__(self, records: "DynamoRecords") -> None:
        self._db = records

    def take(
        self, holder: Holder, at: datetime, ttl: timedelta, exclusive: bool = False
    ) -> Held:
        return self._write(lambda stored: decide(stored, holder, at, ttl, False))

    def renew(self, held: Held, at: datetime, ttl: timedelta) -> Held:
        return self._write(lambda stored: decide(stored, held.holder, at, ttl, True))

    def release(self, held: Held) -> None:
        db = self._db
        deadline = db._deadline()
        turn = 0
        while True:
            item = db._get(PARTITION, SORT_KEY, deadline)
            if item is None or _read(item).holder.id != held.holder.id:
                return
            if not db._transact([self._delete(item)], deadline):
                return
            if time.monotonic() >= deadline:
                raise StoreUnavailableError("the store lock was not confirmed released")
            pause(turn)
            turn += 1

    def _write(self, decision: Callable[[Held | None], Held]) -> Held:
        db = self._db
        deadline = db._deadline()
        token = uuid4().hex
        turn = 0
        while True:
            item = db._get(PARTITION, SORT_KEY, deadline)
            decided = decision(None if item is None else _read(item))
            write = self._replacing(_item(decided, token), item)
            if not db._transact([write], deadline) or self._landed(token, deadline, turn):
                return decided
            turn += 1

    def _replacing(self, item: Item, held: Item | None) -> "TransactWriteItemTypeDef":
        if held is None:
            return self._db._put(item, NOT_THERE)
        return self._db._put(item, HELD, {":token": held["token"]})

    def _delete(self, held: Item) -> "TransactWriteItemTypeDef":
        delete: dict[str, Any] = {
            "TableName": self._db.table_name,
            "Key": {"pk": s(PARTITION), "sk": s(SORT_KEY)},
            "ConditionExpression": HELD,
            "ExpressionAttributeNames": names(HELD),
            "ExpressionAttributeValues": {":token": held["token"]},
        }
        return {"Delete": delete}  # type: ignore[typeddict-item]

    def _landed(self, token: str, deadline: float, turn: int) -> bool:
        """True when this call's own write is stored. Otherwise wait for the next try, or give up."""
        if self._db._token(PARTITION, SORT_KEY, deadline) == token:
            return True
        if time.monotonic() >= deadline:
            raise StoreUnavailableError(
                "the store lock was not confirmed; it may have been written"
            )
        pause(turn)
        return False


def _item(held: Held, token: str) -> Item:
    return {
        "pk": s(PARTITION),
        "sk": s(SORT_KEY),
        "record": s(held.model_dump_json()),
        "version": n(held.version),
        "token": s(token),
    }


def _read(item: Item) -> Held:
    try:
        record = Held.model_validate_json(item["record"]["S"])
        if int(item["version"]["N"]) != record.version:
            raise ValueError("version")
        item["token"]["S"]
    except (KeyError, ValueError, TypeError):
        raise DamagedLoopLockError("the store lock is damaged and cannot be read") from None
    return record
