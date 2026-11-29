"""The milestone and stack records of a run in the DynamoDB table.

Items sit under the run's partition key: `STACK`, and `MILESTONE#<milestone id>`. Each holds
the record as JSON beside its `version` and the `token` of the write that stored it. A save
is one transaction that checks the run exists and the item's version, retried until the
deadline; a reply lost on the way is told from a conflict by the token.
"""

import time
from typing import TYPE_CHECKING
from uuid import uuid4

from relay_domain.stacking import MilestoneRecord, StackRecord
from relay_store.dynamo_io import NOT_THERE, UNKNOWN, pause
from relay_store.dynamo_items import Item, n, run_pk, s, token_of
from relay_store.errors import (
    DamagedStackRecordError,
    StoreUnavailableError,
    UnknownRunError,
)
from relay_store.stack import next_version, require_slug, stale

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

STACK_KEY = "STACK"
MILESTONE_PREFIX = "MILESTONE#"
HELD = "#version = :version"


class DynamoStack:
    def __init__(self, records: "DynamoRecords") -> None:
        self._db = records

    def milestone(self, run_id: str, milestone_id: str) -> MilestoneRecord | None:
        key = f"{MILESTONE_PREFIX}{require_slug(milestone_id)}"
        item = self._read(run_id, key)
        return None if item is None else _milestone(item)

    def milestones(self, run_id: str) -> tuple[MilestoneRecord, ...]:
        items = self._db._query(run_id, MILESTONE_PREFIX, self._db._deadline())
        return tuple(sorted((_milestone(item) for item in items), key=_by_id))

    def save_milestone(
        self, record: MilestoneRecord, expected_version: int | None
    ) -> MilestoneRecord:
        key = f"{MILESTONE_PREFIX}{require_slug(record.milestone_id)}"
        saved = record.model_copy(update={"version": next_version(expected_version)})
        self._save(record.run_id, key, saved.model_dump_json(), saved.version, expected_version)
        return saved

    def stack(self, run_id: str) -> StackRecord | None:
        item = self._read(run_id, STACK_KEY)
        return None if item is None else _stack(item)

    def save_stack(self, record: StackRecord, expected_version: int | None) -> StackRecord:
        saved = record.model_copy(update={"version": next_version(expected_version)})
        self._save(
            record.run_id, STACK_KEY, saved.model_dump_json(), saved.version, expected_version
        )
        return saved

    def _read(self, run_id: str, sort_key: str) -> Item | None:
        deadline = self._db._deadline()
        item = self._db._get(run_pk(run_id), sort_key, deadline)
        if item is None:
            self._db._run(run_id, deadline)
        return item

    def _save(
        self, run_id: str, sort_key: str, body: str, version: int, expected_version: int | None
    ) -> None:
        db = self._db
        deadline = db._deadline()
        token = uuid4().hex
        item: Item = {
            "pk": s(run_pk(run_id)),
            "sk": s(sort_key),
            "record": s(body),
            "version": n(version),
            "token": s(token),
        }
        if expected_version is None:
            write = db._put(item, NOT_THERE)
        else:
            write = db._put(item, HELD, {":version": n(expected_version)})
        turn = 0
        while True:
            failed = db._transact([db._run_exists(run_id), write], deadline)
            if not failed:
                return
            if failed[0] == "ConditionalCheckFailed":
                raise UnknownRunError(f"no run {run_id}")
            if UNKNOWN not in failed:
                held = db._get(run_pk(run_id), sort_key, deadline)
                if held is not None and token_of(held) == token:
                    return
                raise stale(expected_version, None if held is None else _version(held))
            held = db._get(run_pk(run_id), sort_key, deadline)
            if held is not None and token_of(held) == token:
                return
            if time.monotonic() >= deadline:
                raise StoreUnavailableError(
                    f"{sort_key} of {run_id} was not confirmed; it may have been written"
                )
            pause(turn)
            turn += 1


def _by_id(record: MilestoneRecord) -> str:
    return record.milestone_id


def _version(item: Item) -> int:
    return int(item["version"]["N"])


def _milestone(item: Item) -> MilestoneRecord:
    try:
        record = MilestoneRecord.model_validate_json(item["record"]["S"])
    except (KeyError, ValueError):
        raise _damaged(item) from None
    if (
        item["pk"]["S"] != run_pk(record.run_id)
        or item["sk"]["S"] != f"{MILESTONE_PREFIX}{record.milestone_id}"
    ):
        raise _damaged(item)
    return record


def _stack(item: Item) -> StackRecord:
    try:
        record = StackRecord.model_validate_json(item["record"]["S"])
    except (KeyError, ValueError):
        raise _damaged(item) from None
    if item["pk"]["S"] != run_pk(record.run_id):
        raise _damaged(item)
    return record


def _damaged(item: Item) -> DamagedStackRecordError:
    return DamagedStackRecordError(
        f"{item['sk']['S']} of {item['pk']['S'].removeprefix('RUN#')} is damaged and cannot be read"
    )
