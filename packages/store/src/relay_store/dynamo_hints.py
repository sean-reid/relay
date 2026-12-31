"""The hints of a run in the DynamoDB table, items `HINT#<id>` beside the RUN item."""

import time
from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from relay_domain.hints import Hint
from relay_store.dynamo_io import NOT_THERE, UNKNOWN, pause
from relay_store.dynamo_items import Item, n, run_pk, s
from relay_store.errors import StoreUnavailableError, UnknownRunError
from relay_store.hint_rules import HINT_ID, delivered

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

PREFIX = "HINT#"
HELD = "#version = :version"


def _load(item: Item) -> Hint | None:
    try:
        return Hint.model_validate_json(item["record"]["S"])
    except (KeyError, ValueError):
        return None


def get(db: "DynamoRecords", run_id: str, hint_id: str, deadline: float) -> Hint | None:
    if HINT_ID.fullmatch(hint_id) is None:
        return None
    item = db._get(run_pk(run_id), f"{PREFIX}{hint_id}", deadline)
    return None if item is None else _load(item)


def listing(db: "DynamoRecords", run_id: str) -> tuple[Hint, ...]:
    return loaded(db._query(run_id, PREFIX, db._deadline()))


def loaded(items: Iterable[Item]) -> tuple[Hint, ...]:
    """The hints among `items` that load, oldest first."""
    found = [hint for item in items if (hint := _load(item))]
    return tuple(sorted(found, key=lambda hint: (hint.given_at, hint.hint_id)))


def give(db: "DynamoRecords", hint: Hint) -> None:
    deadline = db._deadline()
    if db._get(run_pk(hint.run_id), "RUN", deadline) is None:
        raise UnknownRunError(f"no run {hint.run_id}")
    token = uuid4().hex
    turn = 0
    while True:
        failed = db._transact(
            [db._run_exists(hint.run_id), db._put(_item(hint, token), NOT_THERE)], deadline
        )
        if not failed or db._token(run_pk(hint.run_id), _sort_key(hint), deadline) == token:
            return
        if time.monotonic() >= deadline:
            raise StoreUnavailableError(
                f"the hint {hint.hint_id} was not confirmed; it may have been written"
            )
        pause(turn)
        turn += 1


def deliver(db: "DynamoRecords", hint: Hint, attempt_id: str, at: datetime) -> Hint | None:
    """The write holds only while the stored item is at the version read."""
    deadline = db._deadline()
    token = uuid4().hex
    turn = 0
    while True:
        held = get(db, hint.run_id, hint.hint_id, deadline)
        moved = delivered(held, hint.hint_id, attempt_id, at)
        if moved is None or held is None:
            return None
        write = db._put(_item(moved, token), HELD, {":version": n(held.version)})
        failed = db._transact([write], deadline)
        if not failed or db._token(run_pk(hint.run_id), _sort_key(hint), deadline) == token:
            return moved
        if UNKNOWN in failed and time.monotonic() >= deadline:
            raise StoreUnavailableError(
                f"the delivery of {hint.hint_id} was not confirmed; it may have been written"
            )
        pause(turn)
        turn += 1


def _sort_key(hint: Hint) -> str:
    return f"{PREFIX}{hint.hint_id}"


def _item(hint: Hint, token: str) -> Item:
    return {
        "pk": s(run_pk(hint.run_id)),
        "sk": s(_sort_key(hint)),
        "record": s(hint.model_dump_json()),
        "version": n(hint.version),
        "token": s(token),
    }
