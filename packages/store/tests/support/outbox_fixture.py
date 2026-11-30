import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from records_fixture import T0
from relay_domain.outbox import Failed, Sent
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_outbox import DynamoOutbox
from relay_store.local import LocalStore
from relay_store.local_outbox import LocalOutbox
from relay_store.outbox import OutboxRecords
from relay_store.records import Records

KEY = "run/0194f5a0-0000-7000-8000-000000000001/failed"
KIND = "run_failed"
SENT = Sent()
BROKE = Failed("ChannelError")


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


@pytest.fixture
def outbox(records: Records) -> OutboxRecords:
    if isinstance(records, LocalStore):
        return LocalOutbox(records)
    assert isinstance(records, DynamoRecords)
    return DynamoOutbox(records)


@pytest.fixture
def rival_outbox(records: Records, request: pytest.FixtureRequest) -> OutboxRecords:
    """A second writer on the same store: another instance on disk, another client in the table."""
    if isinstance(records, LocalStore):
        return LocalOutbox(LocalStore(records.root))
    assert isinstance(records, DynamoRecords)
    client = request.getfixturevalue("rival_dynamodb")
    return DynamoOutbox(DynamoRecords(records.table_name, client))


def race[T](actions: list[Callable[[], T]]) -> list[T]:
    """Run every action on its own thread, released together. Any error is raised."""
    start = threading.Barrier(len(actions))
    outcomes: list[T] = []
    errors: list[BaseException] = []

    def work(action: Callable[[], T]) -> None:
        start.wait()
        try:
            outcomes.append(action())
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=work, args=(action,)) for action in actions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]
    return outcomes


def _file(records: LocalStore, key: str | None) -> Path:
    if key is None:
        return records.root / "outbox" / "cutover.json"
    return LocalOutbox(records)._path(key)


def damage(records: Records, key: str, text: str = "{not json") -> None:
    if isinstance(records, LocalStore):
        _file(records, key).write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get("OUTBOX", f"DELIVERY#{key}", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def damage_cutover(records: Records, text: str = "{not json") -> None:
    if isinstance(records, LocalStore):
        _file(records, None).write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get("OUTBOX", "CUTOVER", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def stored_text(records: Records, key: str | None) -> str:
    if isinstance(records, LocalStore):
        return _file(records, key).read_text()
    assert isinstance(records, DynamoRecords)
    sort_key = "CUTOVER" if key is None else f"DELIVERY#{key}"
    item = records._get("OUTBOX", sort_key, 1e12)
    assert item is not None
    return item["record"]["S"]
