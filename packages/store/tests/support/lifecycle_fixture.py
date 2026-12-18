from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from records_fixture import T0
from relay_domain.lifecycle import (
    Alert,
    AlertKind,
    Beat,
    HostUpdate,
    Parked,
    Sleep,
    Why,
)
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.lifecycle import LifecycleRecords
from relay_store.local import LocalStore
from relay_store.local_lifecycle import LocalLifecycle
from relay_store.records import Records

RUN = "0194f5a0-0000-7000-8000-000000000001"


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def sleep_of(when: float = 100, *, runs: int = 1) -> Sleep:
    return Sleep(
        slept_at=at(when),
        wake_at=at(when + 3600),
        cutover_at=at(-86400),
        parked=tuple(
            Parked(run_id=f"{i + 1:064d}", version=i, why=Why.BACKOFF) for i in range(runs)
        ),
        release="v1.4.0",
        limit_usd="40.00",
        status=0,
        host_update=HostUpdate.OK,
    )


def beat_of(when: float, step: str | None = "carry") -> Beat:
    return Beat(at=at(when), host="mac", started_at=at(0), cycle=1, boot="boot-1", step=step)


def alert_of(when: float, key: str = "start-1") -> Alert:
    return Alert(kind=AlertKind.START_FAILED, at=at(when), key=key)


@pytest.fixture
def lifecycle(records: Records) -> LifecycleRecords:
    if isinstance(records, LocalStore):
        return LocalLifecycle(records)
    assert isinstance(records, DynamoRecords)
    return DynamoLifecycle(records)


@pytest.fixture
def rival_lifecycle(records: Records, request: pytest.FixtureRequest) -> LifecycleRecords:
    """A second process on the same store: another instance on disk, another client in the table."""
    if isinstance(records, LocalStore):
        return LocalLifecycle(LocalStore(records.root))
    assert isinstance(records, DynamoRecords)
    client = request.getfixturevalue("rival_dynamodb")
    return DynamoLifecycle(DynamoRecords(records.table_name, client))


def record_path(records: LocalStore) -> Path:
    return records.root / "lifecycle.json"


def damage(records: Records, text: str = "{not json") -> None:
    """Replace the record's text and nothing else, so a token or a version still matches."""
    if isinstance(records, LocalStore):
        record_path(records).write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get("LIFECYCLE", "LIFECYCLE", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def damage_start(records: Records, text: str = "{not json") -> None:
    """Replace the start request with text that does not load."""
    if isinstance(records, LocalStore):
        (records.root / "lifecycle-start.json").write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = {"pk": {"S": "LIFECYCLE"}, "sk": {"S": "START"}, "record": {"S": text}}
    records.client.put_item(TableName=records.table_name, Item=item)


def damage_slots(records: Records, text: str = "{not json") -> None:
    """Replace the running slots with text that does not load."""
    if isinstance(records, LocalStore):
        (records.root / "lifecycle-slots.json").write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = {"pk": {"S": "LIFECYCLE"}, "sk": {"S": "SLOTS"}, "record": {"S": text}}
    records.client.put_item(TableName=records.table_name, Item=item)


def delete(records: Records) -> None:
    """Remove the record, the recovery the store documents as always safe."""
    if isinstance(records, LocalStore):
        record_path(records).unlink()
        return
    assert isinstance(records, DynamoRecords)
    records.client.delete_item(
        TableName=records.table_name, Key={"pk": {"S": "LIFECYCLE"}, "sk": {"S": "LIFECYCLE"}}
    )


def stored_text(records: Records) -> str:
    if isinstance(records, LocalStore):
        return record_path(records).read_text()
    assert isinstance(records, DynamoRecords)
    item = records._get("LIFECYCLE", "LIFECYCLE", 1e12)
    assert item is not None
    return item["record"]["S"]


class Counting:
    """A client that counts the calls it passes on."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.calls: dict[str, int] = {}

    def __getattr__(self, name: str) -> Any:
        target = getattr(self.client, name)
        if not callable(target):
            return target

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.calls[name] = self.calls.get(name, 0) + 1
            return target(*args, **kwargs)

        return counted
