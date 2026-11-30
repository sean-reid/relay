from pathlib import Path

import pytest
from outbox_fixture import BROKE, KEY, KIND, SENT, at, damage, damage_cutover, stored_text

from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_outbox import DynamoOutbox
from relay_store.errors import DamagedOutboxError
from relay_store.local import LocalStore
from relay_store.local_outbox import LocalOutbox
from relay_store.outbox import OutboxRecords
from relay_store.records import Records

OTHER = "month/2026-11"


def test_a_delivery_that_does_not_load_is_an_error_and_a_record_does_not_overwrite_it(
    records: Records, outbox: OutboxRecords
) -> None:
    outbox.record(KEY, KIND, BROKE, at(1))
    damage(records, KEY)
    with pytest.raises(DamagedOutboxError, match="damaged"):
        outbox.get(KEY)
    for outcome in (SENT, BROKE):
        with pytest.raises(DamagedOutboxError):
            outbox.record(KEY, KIND, outcome, at(2))
    with pytest.raises(DamagedOutboxError):
        outbox.known([KEY])
    assert stored_text(records, KEY) == "{not json"


def test_a_delivery_that_belongs_to_another_key_is_damaged(
    records: Records, outbox: OutboxRecords
) -> None:
    outbox.record(KEY, KIND, SENT, at(1))
    foreign = outbox.record(OTHER, "month_limit", SENT, at(1))
    damage(records, KEY, foreign.model_dump_json())
    with pytest.raises(DamagedOutboxError):
        outbox.get(KEY)
    with pytest.raises(DamagedOutboxError):
        outbox.record(KEY, KIND, BROKE, at(2))
    assert outbox.get(OTHER) == foreign


def test_a_damaged_delivery_does_not_touch_another_key(
    records: Records, outbox: OutboxRecords
) -> None:
    outbox.record(KEY, KIND, SENT, at(1))
    damage(records, KEY)
    assert outbox.record(OTHER, "month_limit", SENT, at(2)).version == 0
    assert outbox.get(OTHER) is not None


def test_a_delivery_that_breaks_the_contract_is_damaged(
    records: Records, outbox: OutboxRecords
) -> None:
    sent = outbox.record(KEY, KIND, SENT, at(1))
    damage(records, KEY, sent.model_dump_json().replace('"sent"', '"failed"'))
    with pytest.raises(DamagedOutboxError):
        outbox.get(KEY)


def test_a_cutover_that_does_not_load_is_an_error_and_is_not_overwritten(
    records: Records, outbox: OutboxRecords
) -> None:
    outbox.set_cutover(at(1))
    damage_cutover(records)
    with pytest.raises(DamagedOutboxError, match="damaged"):
        outbox.cutover()
    with pytest.raises(DamagedOutboxError):
        outbox.set_cutover(at(2))
    assert stored_text(records, None) == "{not json"


def test_a_delivery_that_is_not_utf8_is_damaged_and_its_bytes_are_kept(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "store")
    outbox = LocalOutbox(store)
    outbox.record(KEY, KIND, SENT, at(1))
    (path,) = (store.root / "outbox").glob("*.json")
    path.write_bytes(b"\xff\xfe{")
    with pytest.raises(DamagedOutboxError, match="damaged"):
        outbox.get(KEY)
    with pytest.raises(DamagedOutboxError):
        outbox.record(KEY, KIND, BROKE, at(2))
    assert path.read_bytes() == b"\xff\xfe{"


def test_a_delivery_file_holding_another_keys_record_is_damaged(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "store")
    outbox = LocalOutbox(store)
    outbox.record(KEY, KIND, SENT, at(1))
    outbox.record(OTHER, "month_limit", SENT, at(1))
    files = list((store.root / "outbox").glob("*.json"))
    mine = next(path for path in files if KEY in path.read_text())
    theirs = next(path for path in files if OTHER in path.read_text())
    mine.write_bytes(theirs.read_bytes())
    with pytest.raises(DamagedOutboxError):
        outbox.get(KEY)


@pytest.mark.parametrize("attribute", ["version", "token"])
def test_an_item_missing_its_version_or_token_is_damaged(
    dynamo: DynamoRecords, attribute: str
) -> None:
    outbox = DynamoOutbox(dynamo)
    outbox.record(KEY, KIND, BROKE, at(1))
    item = dynamo._get("OUTBOX", f"DELIVERY#{KEY}", 1e12)
    assert item is not None
    del item[attribute]
    dynamo.client.put_item(TableName=dynamo.table_name, Item=item)
    with pytest.raises(DamagedOutboxError):
        outbox.get(KEY)
    with pytest.raises(DamagedOutboxError):
        outbox.record(KEY, KIND, SENT, at(2))
    assert dynamo._get("OUTBOX", f"DELIVERY#{KEY}", 1e12) == item


def test_an_item_with_a_version_that_is_not_a_number_is_damaged(dynamo: DynamoRecords) -> None:
    outbox = DynamoOutbox(dynamo)
    outbox.record(KEY, KIND, BROKE, at(1))
    item = dynamo._get("OUTBOX", f"DELIVERY#{KEY}", 1e12)
    assert item is not None
    item["version"] = {"S": "1"}
    dynamo.client.put_item(TableName=dynamo.table_name, Item=item)
    with pytest.raises(DamagedOutboxError):
        outbox.known([KEY])
