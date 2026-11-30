import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest

from records_fixture import T0, move
from relay_domain.control import Wanted
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState
from relay_store.control import ControlRecords, Decided
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_control import DynamoControl
from relay_store.errors import CancellingError, NotLiveError, NotPausedError
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl
from relay_store.records import Records

PHONE = Actor(kind=ActorKind.OWNER, id="phone")
PAUSED, RUNNING, CANCELLED = Wanted.PAUSED, Wanted.RUNNING, Wanted.CANCELLED


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


@pytest.fixture
def control(records: Records) -> ControlRecords:
    if isinstance(records, LocalStore):
        return LocalControl(records)
    assert isinstance(records, DynamoRecords)
    return DynamoControl(records)


def go(records: Records, run_id: str, target: RunState, minutes: int = 1) -> None:
    move(records, records.run(run_id), target, minutes)


def damage_run_control(records: Records, run_id: str, text: str = "{not json") -> None:
    if isinstance(records, LocalStore):
        (records._run_directory(run_id) / "control.json").write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get(f"RUN#{run_id}", "CONTROL", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def damage_store_control(records: Records, text: str = "{not json") -> None:
    if isinstance(records, LocalStore):
        (records.root / "control.json").write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get("STORE", "CONTROL", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def stored_text(records: Records, run_id: str | None) -> str:
    if isinstance(records, LocalStore):
        base = records.root if run_id is None else records._run_directory(run_id)
        return (base / "control.json").read_text()
    assert isinstance(records, DynamoRecords)
    pk = "STORE" if run_id is None else f"RUN#{run_id}"
    item = records._get(pk, "CONTROL", 1e12)
    assert item is not None
    return item["record"]["S"]


def race(actions: list[Callable[[], Decided[Any]]]) -> list[Decided[Any] | Exception]:
    start = threading.Barrier(len(actions))
    outcomes: list[Decided[Any] | Exception] = []

    def work(action: Callable[[], Decided[Any]]) -> None:
        start.wait()
        try:
            outcomes.append(action())
        except (CancellingError, NotLiveError, NotPausedError) as error:
            outcomes.append(error)

    threads = [threading.Thread(target=work, args=(action,)) for action in actions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes


@pytest.fixture
def rival(records: Records, request: pytest.FixtureRequest) -> ControlRecords:
    """A second writer on the same store: another instance on disk, another client in the table."""
    if isinstance(records, LocalStore):
        return LocalControl(LocalStore(records.root))
    assert isinstance(records, DynamoRecords)
    client = request.getfixturevalue("rival_dynamodb")
    return DynamoControl(DynamoRecords(records.table_name, client))
