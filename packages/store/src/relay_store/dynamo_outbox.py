"""What was sent, in the DynamoDB table.

A delivery is the item `DELIVERY#<key>` and the cutover is the item `CUTOVER`, both under the
partition key `OUTBOX`. Neither carries the index attributes, and no query reads that
partition, so run listing, question listing, and every run's own queries never see them. Each
holds the record as JSON beside its `version` and the `token` of the write that stored it. A
change is one transaction, compare-and-set on the item's version; a reply lost on the way is
told from a conflict by the token.
"""

import time
from collections.abc import Collection
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import BaseModel

from relay_domain.outbox import Cutover, Delivery, Outcome
from relay_store.dynamo_io import NOT_THERE, batch_get_keys, pause
from relay_store.dynamo_items import Item, n, s
from relay_store.errors import DamagedOutboxError, StoreUnavailableError
from relay_store.outbox import require_key
from relay_store.outbox_rules import decide

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

    from relay_store.dynamo import DynamoRecords

PARTITION = "OUTBOX"
DELIVERY_PREFIX = "DELIVERY#"
CUTOVER = "CUTOVER"
HELD = "#version = :version"


class DynamoOutbox:
    def __init__(self, records: "DynamoRecords") -> None:
        self._db = records

    def get(self, key: str) -> Delivery | None:
        item = self._db._get(PARTITION, _sort_key(key), self._db._deadline())
        return None if item is None else _delivery(item, key)

    def known(self, keys: Collection[str]) -> dict[str, Delivery]:
        wanted = {_sort_key(key): key for key in keys}
        items = batch_get_keys(
            self._db.client,
            self._db.table_name,
            [(PARTITION, sort_key) for sort_key in wanted],
            self._db._deadline(),
        )
        return {wanted[item["sk"]["S"]]: _delivery(item, wanted[item["sk"]["S"]]) for item in items}

    def record(self, key: str, kind: str, outcome: Outcome, at: datetime) -> Delivery:
        db = self._db
        sort_key = _sort_key(key)
        deadline = db._deadline()
        token = uuid4().hex
        turn = 0
        while True:
            item = db._get(PARTITION, sort_key, deadline)
            decided = decide(key, kind, None if item is None else _delivery(item, key), outcome, at)
            if not decided.changed:
                return decided.delivery
            stored = _item(sort_key, decided.delivery, decided.delivery.version, token)
            if not db._transact([self._replacing(stored, item)], deadline) or self._landed(
                sort_key, token, deadline, turn
            ):
                return decided.delivery
            turn += 1

    def cutover(self) -> datetime | None:
        item = self._db._get(PARTITION, CUTOVER, self._db._deadline())
        return None if item is None else _cutover(item).at

    def set_cutover(self, at: datetime) -> datetime:
        db = self._db
        deadline = db._deadline()
        token = uuid4().hex
        turn = 0
        while True:
            item = db._get(PARTITION, CUTOVER, deadline)
            if item is not None:
                return _cutover(item).at
            stored = _item(CUTOVER, Cutover(schema_version="1.0", at=at), 0, token)
            if not db._transact([db._put(stored, NOT_THERE)], deadline) or self._landed(
                CUTOVER, token, deadline, turn
            ):
                return at
            turn += 1

    def _replacing(self, item: Item, held: Item | None) -> "TransactWriteItemTypeDef":
        if held is None:
            return self._db._put(item, NOT_THERE)
        return self._db._put(item, HELD, {":version": held["version"]})

    def _landed(self, sort_key: str, token: str, deadline: float, turn: int) -> bool:
        """True when this call's own write is stored. Otherwise wait for the next try, or give up."""
        if self._db._token(PARTITION, sort_key, deadline) == token:
            return True
        if time.monotonic() >= deadline:
            raise StoreUnavailableError(
                f"{sort_key} in the outbox was not confirmed; it may have been written"
            )
        pause(turn)
        return False


def _sort_key(key: str) -> str:
    return f"{DELIVERY_PREFIX}{require_key(key)}"


def _item(sort_key: str, record: BaseModel, version: int, token: str) -> Item:
    return {
        "pk": s(PARTITION),
        "sk": s(sort_key),
        "record": s(record.model_dump_json()),
        "version": n(version),
        "token": s(token),
    }


def _delivery(item: Item, key: str) -> Delivery:
    try:
        _require_stamps(item)
        record = Delivery.model_validate_json(item["record"]["S"])
    except (KeyError, ValueError, TypeError):
        raise _damaged(item) from None
    if record.key != key or item["sk"]["S"] != _sort_key(key):
        raise _damaged(item)
    return record


def _cutover(item: Item) -> Cutover:
    try:
        _require_stamps(item)
        return Cutover.model_validate_json(item["record"]["S"])
    except (KeyError, ValueError, TypeError):
        raise _damaged(item) from None


def _require_stamps(item: Item) -> None:
    """Raise unless the item carries a numeric `version` and a `token`."""
    int(item["version"]["N"])
    item["token"]["S"]


def _damaged(item: Item) -> DamagedOutboxError:
    return DamagedOutboxError(f"the outbox item {item['sk']['S']} is damaged and cannot be read")
