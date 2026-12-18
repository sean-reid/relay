"""The lifecycle record in the DynamoDB table.

The record is the item `LIFECYCLE` under the partition key `LIFECYCLE`, a partition of its own so
that a role can be allowed to write it and nothing else in the table. It carries no index
attribute, and no query reads it, so run listing and every run's own queries never see it. The
item holds the record as JSON beside its `version` and the `token` of the write that stored
it. A change is one transaction, compare-and-set on the token and the record text of the write
it replaces, or on the item's absence; a reply lost on the way is told from a conflict by the
token. The store keeps the last record it read or wrote with its token, so a write after one
needs no read. The text in the condition makes a record damaged in place fail the write, and
the re-read then refuses it.
"""

import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from relay_domain.lifecycle import Alert, Beat, LifecycleRecord, Sleep
from relay_domain.running_release import RunningRelease
from relay_domain.running_slots import RunningSlots
from relay_domain.start_request import StartRequest
from relay_store.dynamo_io import NOT_THERE, UNKNOWN, pause
from relay_store.dynamo_items import Item, n, s
from relay_store.errors import (
    DamagedLifecycleError,
    LifecycleRaceError,
    LifecycleTimeError,
    StoreUnavailableError,
)
from relay_store.lifecycle import BEAT_TRIES, WRITE_TRIES
from relay_store.lifecycle_rules import decide, require_near

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

    from relay_store.dynamo import DynamoRecords

PARTITION = "LIFECYCLE"
SORT_KEY = "LIFECYCLE"
START_KEY = "START"
RELEASE_KEY = "RELEASE"
SLOTS_KEY = "SLOTS"
UNCHANGED = "#token = :token AND #record = :record"


@dataclass(frozen=True)
class _Stored:
    """The record as the table last held it, None when it held nothing, with its token."""

    record: LifecycleRecord | None
    token: str | None
    text: str | None


class DynamoLifecycle:
    def __init__(self, records: "DynamoRecords") -> None:
        self._db = records
        self._seen: _Stored | None = None
        self._guard = threading.Lock()

    def read(self) -> LifecycleRecord | None:
        with self._guard:
            self._seen = _stored(self._db._get(PARTITION, SORT_KEY, self._db._deadline()))
            return self._seen.record

    def sleep(self, sleep: Sleep, at: datetime) -> LifecycleRecord:
        require_near(sleep, at)
        return self._write(WRITE_TRIES, at, sleep=sleep)

    def woke(self, at: datetime) -> LifecycleRecord:
        return self._write(WRITE_TRIES, at, restart=True, sleep=None, beat=None)

    def beat(self, beat: Beat) -> LifecycleRecord:
        return self._write(BEAT_TRIES, beat.at, beat=beat)

    def alerted(self, alert: Alert) -> LifecycleRecord:
        return self._write(WRITE_TRIES, alert.at, alert=alert)

    def quiet(self, at: datetime) -> LifecycleRecord:
        return self._write(WRITE_TRIES, at, alert=None)

    def start_requested(self, at: datetime) -> None:
        """Store the time of an accepted start, replacing the last. One try, no condition."""
        db = self._db
        made = StartRequest(schema_version="1.0", requested_at=at)
        item = {"pk": s(PARTITION), "sk": s(START_KEY), "record": s(made.model_dump_json())}
        failed = db._transact([db._put(item)], db._deadline())
        if failed:
            raise StoreUnavailableError("the start request was not confirmed")

    def requested_start(self) -> StartRequest | None:
        item = self._db._get(PARTITION, START_KEY, self._db._deadline())
        if item is None:
            return None
        try:
            return StartRequest.model_validate_json(item["record"]["S"])
        except (KeyError, ValueError, TypeError):
            return None

    def running(self, running: RunningRelease) -> None:
        """Store the release the loop runs, replacing the last. One try, no condition."""
        db = self._db
        item = {"pk": s(PARTITION), "sk": s(RELEASE_KEY), "record": s(running.model_dump_json())}
        if db._transact([db._put(item)], db._deadline()):
            raise StoreUnavailableError("the running release was not confirmed")

    def running_release(self) -> RunningRelease | None:
        item = self._db._get(PARTITION, RELEASE_KEY, self._db._deadline())
        if item is None:
            return None
        try:
            return RunningRelease.model_validate_json(item["record"]["S"])
        except (KeyError, ValueError, TypeError):
            return None

    def running_slots(self, running: RunningSlots) -> None:
        """Store the steps in slots, replacing the last. One try, no condition."""
        db = self._db
        item = {"pk": s(PARTITION), "sk": s(SLOTS_KEY), "record": s(running.model_dump_json())}
        if db._transact([db._put(item)], db._deadline()):
            raise StoreUnavailableError("the running slots were not confirmed")

    def slots(self) -> RunningSlots | None:
        item = self._db._get(PARTITION, SLOTS_KEY, self._db._deadline())
        if item is None:
            return None
        try:
            return RunningSlots.model_validate_json(item["record"]["S"])
        except (KeyError, ValueError, TypeError):
            return None

    def _write(self, tries: int, at: datetime, **parts: Any) -> LifecycleRecord:
        db = self._db
        deadline = db._deadline()
        token = uuid4().hex
        with self._guard:
            seen = self._seen
            for turn in range(tries):
                fresh = seen is None
                if seen is None:
                    seen = _stored(db._get(PARTITION, SORT_KEY, deadline))
                try:
                    decided = decide(seen.record, at, **parts)
                except LifecycleTimeError:
                    if fresh:
                        raise
                    seen = _stored(db._get(PARTITION, SORT_KEY, deadline))
                    decided = decide(seen.record, at, **parts)
                item = _item(decided, token)
                failed = db._transact([self._replacing(item, seen)], deadline)
                if not failed:
                    self._seen = _Stored(decided, token, item["record"]["S"])
                    return decided
                seen = _stored(db._get(PARTITION, SORT_KEY, deadline))
                if seen.token == token:
                    self._seen = seen
                    return decided
                self._seen = seen
                if UNKNOWN in failed and time.monotonic() >= deadline:
                    raise StoreUnavailableError(
                        "the lifecycle record was not confirmed; it may have been written"
                    )
                pause(turn)
        raise LifecycleRaceError("the lifecycle record kept changing; nothing was written")

    def _replacing(self, item: Item, seen: _Stored) -> "TransactWriteItemTypeDef":
        if seen.record is None or seen.token is None or seen.text is None:
            return self._db._put(item, NOT_THERE)
        values = {":token": s(seen.token), ":record": s(seen.text)}
        return self._db._put(item, UNCHANGED, values)


def _item(record: LifecycleRecord, token: str) -> Item:
    return {
        "pk": s(PARTITION),
        "sk": s(SORT_KEY),
        "record": s(record.model_dump_json()),
        "version": n(record.version),
        "token": s(token),
    }


def _stored(item: Item | None) -> _Stored:
    if item is None:
        return _Stored(None, None, None)
    try:
        text = item["record"]["S"]
        record = LifecycleRecord.model_validate_json(text)
        if int(item["version"]["N"]) != record.version:
            raise ValueError("version")
        token = item["token"]["S"]
    except (KeyError, ValueError, TypeError):
        raise DamagedLifecycleError("the lifecycle record is damaged and cannot be read") from None
    return _Stored(record, token, text)
