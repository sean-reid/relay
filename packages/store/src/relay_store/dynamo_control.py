"""The owner's controls in the DynamoDB table.

A run's control is the item `CONTROL` under the run's partition key. The store switch is the
item `CONTROL` under the partition key `STORE`. Each holds the record as JSON beside its
`version` and the `token` of the write that stored it. A change is one transaction,
compare-and-set on the item's version; a run's change also checks that the run is still in the
state the decision read. A reply lost on the way is told from a conflict by the token.
"""

import time
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from relay_domain.control import NEVER_PAUSED, RunControl, StoreControl, Wanted
from relay_domain.events import Actor
from relay_store.control import Decided
from relay_store.control_rules import decide_run, decide_store, ensure_cancellable
from relay_store.dynamo_io import NOT_THERE, condition_write, pause
from relay_store.dynamo_items import Item, n, run_pk, s
from relay_store.errors import DamagedControlError, StoreUnavailableError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

    from relay_store.dynamo import DynamoRecords

SORT_KEY = "CONTROL"
STORE_PK = "STORE"
HELD = "#version = :version"


class DynamoControl:
    def __init__(self, records: "DynamoRecords") -> None:
        self._db = records

    def control(self, run_id: str) -> RunControl | None:
        deadline = self._db._deadline()
        item = self._db._get(run_pk(run_id), SORT_KEY, deadline)
        if item is None:
            self._db._run(run_id, deadline)
            return None
        return _run_control(item)

    def request(
        self, run_id: str, wanted: Wanted, actor: Actor, at: datetime
    ) -> Decided[RunControl]:
        db = self._db
        deadline = db._deadline()
        token = uuid4().hex
        turn = 0
        while True:
            stored = db._run(run_id, deadline)
            item = db._get(run_pk(run_id), SORT_KEY, deadline)
            held = None if item is None else _run_control(item)
            decided = decide_run(run_id, stored.state, held, wanted, actor, at)
            if not decided.changed:
                return decided
            if wanted is Wanted.CANCELLED:
                ensure_cancellable(db, run_id)
            writes = [
                condition_write(
                    db.table_name,
                    run_pk(run_id),
                    "RUN",
                    "#state = :state",
                    {":state": s(stored.state.value)},
                ),
                self._replacing(
                    _item(run_pk(run_id), decided.control, decided.control.version, token), item
                ),
            ]
            if not db._transact(writes, deadline) or self._landed(
                run_pk(run_id), token, deadline, turn
            ):
                return decided
            turn += 1

    def store_control(self) -> StoreControl:
        item = self._db._get(STORE_PK, SORT_KEY, self._db._deadline())
        return NEVER_PAUSED if item is None else _store_control(item)

    def set_store(
        self, paused: bool, actor: Actor, at: datetime, if_version: int | None = None
    ) -> Decided[StoreControl]:
        db = self._db
        deadline = db._deadline()
        token = uuid4().hex
        turn = 0
        while True:
            item = db._get(STORE_PK, SORT_KEY, deadline)
            held = NEVER_PAUSED if item is None else _store_control(item)
            if if_version is not None and held.version != if_version:
                return Decided(held, False)
            decided = decide_store(held, paused, actor, at)
            if not decided.changed:
                return decided
            write = self._replacing(
                _item(STORE_PK, decided.control, decided.control.version, token), item
            )
            if not db._transact([write], deadline) or self._landed(STORE_PK, token, deadline, turn):
                return decided
            turn += 1

    def _replacing(self, item: Item, held: Item | None) -> "TransactWriteItemTypeDef":
        if held is None:
            return self._db._put(item, NOT_THERE)
        return self._db._put(item, HELD, {":version": held["version"]})

    def _landed(self, pk: str, token: str, deadline: float, turn: int) -> bool:
        """True when this call's own write is stored. Otherwise wait for the next try, or give up."""
        if self._db._token(pk, SORT_KEY, deadline) == token:
            return True
        if time.monotonic() >= deadline:
            raise StoreUnavailableError(
                f"the control of {pk.removeprefix('RUN#')} was not confirmed; it may have been written"
            )
        pause(turn)
        return False


def _item(pk: str, record: RunControl | StoreControl, version: int, token: str) -> Item:
    return {
        "pk": s(pk),
        "sk": s(SORT_KEY),
        "record": s(record.model_dump_json()),
        "version": n(version),
        "token": s(token),
    }


def _run_control(item: Item) -> RunControl:
    try:
        _require_stamps(item)
        record = RunControl.model_validate_json(item["record"]["S"])
    except (KeyError, ValueError, TypeError):
        raise _damaged(item) from None
    if item["pk"]["S"] != run_pk(record.run_id):
        raise _damaged(item)
    return record


def _store_control(item: Item) -> StoreControl:
    try:
        _require_stamps(item)
        return StoreControl.model_validate_json(item["record"]["S"])
    except (KeyError, ValueError, TypeError):
        raise _damaged(item) from None


def _require_stamps(item: Item) -> None:
    """Raise unless the item carries a numeric `version` and a `token`."""
    int(item["version"]["N"])
    item["token"]["S"]


def _damaged(item: Item) -> DamagedControlError:
    return DamagedControlError(f"the control at {item['pk']['S']} is damaged and cannot be read")
