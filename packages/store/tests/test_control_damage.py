from pathlib import Path

import pytest
from control_fixture import (
    CANCELLED,
    PAUSED,
    PHONE,
    at,
    damage_run_control,
    damage_store_control,
    stored_text,
)

from bundle_fixture import Bundle
from records_fixture import damage_attempt, damage_task, make_attempt, make_task, submit_run
from relay_domain.control import Wanted
from relay_store.control import ControlRecords
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_control import DynamoControl
from relay_store.errors import (
    DamagedControlError,
    UncancellableError,
)
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl
from relay_store.records import Records

UNKNOWN_RUN = "0194f5a0-0000-7000-8000-000000000009"


def test_a_run_control_that_does_not_load_is_an_error_and_a_request_does_not_overwrite_it(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    control.request(run_id, PAUSED, PHONE, at(1))
    damage_run_control(records, run_id)
    with pytest.raises(DamagedControlError, match="damaged"):
        control.control(run_id)
    for wanted in Wanted:
        with pytest.raises(DamagedControlError):
            control.request(run_id, wanted, PHONE, at(2))
    assert stored_text(records, run_id) == "{not json"


@pytest.mark.parametrize("damaged", ["task", "attempt"])
def test_a_cancel_is_refused_while_a_record_it_reads_does_not_load(
    records: Records, control: ControlRecords, run_id: str, damaged: str
) -> None:
    task = make_task(records, run_id)
    attempt = make_attempt(records, task, 1)
    if damaged == "task":
        damage_task(records, task)
    else:
        damage_attempt(records, attempt)
    with pytest.raises(UncancellableError, match="cannot be cancelled"):
        control.request(run_id, CANCELLED, PHONE, at(2))
    assert control.control(run_id) is None
    assert control.request(run_id, PAUSED, PHONE, at(3)).changed


def test_a_cancel_asked_before_a_record_was_damaged_is_kept(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    task = make_task(records, run_id)
    asked = control.request(run_id, CANCELLED, PHONE, at(1))
    damage_task(records, task)
    again = control.request(run_id, CANCELLED, PHONE, at(2))
    assert (again.changed, again.control) == (False, asked.control)


def test_a_control_that_loads_but_belongs_to_another_run_is_damaged(
    records: Records, control: ControlRecords, bundle: Bundle, run_id: str
) -> None:
    other = submit_run(records, bundle, key="key-2")
    control.request(run_id, PAUSED, PHONE, at(1))
    foreign = control.request(other, PAUSED, PHONE, at(1)).control
    damage_run_control(records, run_id, foreign.model_dump_json())
    with pytest.raises(DamagedControlError):
        control.control(run_id)
    assert control.control(other) == foreign


def test_a_damaged_run_control_does_not_touch_another_run(
    records: Records, control: ControlRecords, bundle: Bundle, run_id: str
) -> None:
    other = submit_run(records, bundle, key="key-2")
    control.request(run_id, PAUSED, PHONE, at(1))
    damage_run_control(records, run_id)
    assert control.request(other, PAUSED, PHONE, at(2)).changed


def test_a_store_control_that_does_not_load_is_an_error_and_a_change_does_not_overwrite_it(
    records: Records, control: ControlRecords
) -> None:
    control.set_store(True, PHONE, at(1))
    damage_store_control(records)
    with pytest.raises(DamagedControlError, match="damaged"):
        control.store_control()
    for paused in (True, False):
        with pytest.raises(DamagedControlError):
            control.set_store(paused, PHONE, at(2))
    assert stored_text(records, None) == "{not json"


def test_a_store_control_with_overlapping_spans_is_damaged(
    records: Records, control: ControlRecords
) -> None:
    control.set_store(True, PHONE, at(1))
    control.set_store(False, PHONE, at(5))
    held = control.store_control()
    overlapping = held.model_copy(update={"spans": ((at(1), at(5)), (at(3), at(4)))})
    damage_store_control(records, overlapping.model_dump_json())
    with pytest.raises(DamagedControlError):
        control.store_control()
    with pytest.raises(DamagedControlError):
        control.set_store(True, PHONE, at(9))


def test_a_run_control_that_is_not_utf8_is_damaged_and_its_bytes_are_kept(
    tmp_path: Path, bundle: Bundle
) -> None:
    store = LocalStore(tmp_path / "store")
    control = LocalControl(store)
    run = submit_run(store, bundle)
    path = store.root / "runs" / run / "control.json"
    path.write_bytes(b"\xff\xfe{")
    with pytest.raises(DamagedControlError, match="damaged"):
        control.control(run)
    for wanted in Wanted:
        with pytest.raises(DamagedControlError):
            control.request(run, wanted, PHONE, at(1))
    assert path.read_bytes() == b"\xff\xfe{"


def test_a_store_control_that_is_not_utf8_is_damaged_and_its_bytes_are_kept(
    tmp_path: Path,
) -> None:
    store = LocalStore(tmp_path / "store")
    control = LocalControl(store)
    store.root.mkdir(parents=True)
    path = store.root / "control.json"
    path.write_bytes(b"\xc3\x28")
    with pytest.raises(DamagedControlError, match="damaged"):
        control.store_control()
    for paused in (True, False):
        with pytest.raises(DamagedControlError):
            control.set_store(paused, PHONE, at(1))
    assert path.read_bytes() == b"\xc3\x28"


@pytest.mark.parametrize("attribute", ["version", "token"])
@pytest.mark.parametrize("store_wide", [False, True])
def test_an_item_missing_its_version_or_token_is_damaged(
    dynamo: DynamoRecords, bundle: Bundle, attribute: str, store_wide: bool
) -> None:
    run_id = submit_run(dynamo, bundle)
    control = DynamoControl(dynamo)
    if store_wide:
        control.set_store(True, PHONE, at(1))
    else:
        control.request(run_id, PAUSED, PHONE, at(1))
    pk = "STORE" if store_wide else f"RUN#{run_id}"
    item = dynamo._get(pk, "CONTROL", 1e12)
    assert item is not None
    del item[attribute]
    dynamo.client.put_item(TableName=dynamo.table_name, Item=item)
    with pytest.raises(DamagedControlError):
        control.store_control() if store_wide else control.control(run_id)
    with pytest.raises(DamagedControlError):
        control.set_store(False, PHONE, at(2)) if store_wide else control.request(
            run_id, CANCELLED, PHONE, at(2)
        )
    assert dynamo._get(pk, "CONTROL", 1e12) == item


def test_an_item_with_a_version_that_is_not_a_number_is_damaged(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    run_id = submit_run(dynamo, bundle)
    control = DynamoControl(dynamo)
    control.request(run_id, PAUSED, PHONE, at(1))
    item = dynamo._get(f"RUN#{run_id}", "CONTROL", 1e12)
    assert item is not None
    item["version"] = {"S": "1"}
    dynamo.client.put_item(TableName=dynamo.table_name, Item=item)
    with pytest.raises(DamagedControlError):
        control.control(run_id)
