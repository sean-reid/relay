import pytest
from control_fixture import (
    PAUSED,
    PHONE,
    at,
    damage_run_control,
    damage_store_control,
    stored_text,
)

from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_domain.control import Wanted
from relay_store.control import ControlRecords
from relay_store.errors import (
    DamagedControlError,
)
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
