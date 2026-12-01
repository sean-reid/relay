from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from records_fixture import T0
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_loop_lock import DynamoLoopLock
from relay_store.local import LocalStore
from relay_store.local_loop_lock import LocalLoopLock
from relay_store.loop_lock import Holder, LoopLock
from relay_store.records import Records

TTL = timedelta(minutes=5)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def holder(
    name: str,
    started: float = 0,
    *,
    host: str | None = None,
    machine: str | None = None,
    boot: str | None = None,
) -> Holder:
    """A holder whose id is `name` in hex, so tests read as who holds what."""
    return Holder(
        id=name.encode().hex().ljust(32, "0"),
        host=host or f"host-{name}",
        started_at=at(started),
        machine=machine,
        boot=boot,
    )


@pytest.fixture
def lock(records: Records) -> LoopLock:
    if isinstance(records, LocalStore):
        return LocalLoopLock(records)
    assert isinstance(records, DynamoRecords)
    return DynamoLoopLock(records)


@pytest.fixture
def rival_lock(records: Records, request: pytest.FixtureRequest) -> LoopLock:
    """A second process on the same store: another instance on disk, another client in the table."""
    if isinstance(records, LocalStore):
        return LocalLoopLock(LocalStore(records.root))
    assert isinstance(records, DynamoRecords)
    client = request.getfixturevalue("rival_dynamodb")
    return DynamoLoopLock(DynamoRecords(records.table_name, client))


def record_path(records: LocalStore) -> Path:
    return records.root / "loop-lock.json"


def damage(records: Records, text: str = "{not json") -> None:
    if isinstance(records, LocalStore):
        record_path(records).write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get("STORE", "LOOP_LOCK", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def stored_text(records: Records) -> str:
    if isinstance(records, LocalStore):
        return record_path(records).read_text()
    assert isinstance(records, DynamoRecords)
    item = records._get("STORE", "LOOP_LOCK", 1e12)
    assert item is not None
    return item["record"]["S"]


def is_stored(records: Records) -> bool:
    if isinstance(records, LocalStore):
        return record_path(records).exists()
    assert isinstance(records, DynamoRecords)
    return records._get("STORE", "LOOP_LOCK", 1e12) is not None


def snapshot(records: Records, run_id: str) -> tuple[Any, ...]:
    return (
        records.run(run_id),
        records.runs(),
        records.events(run_id),
        records.tasks(run_id),
        records.pending_questions(),
        records.summaries([run_id]),
        records.publish_request(run_id),
    )
