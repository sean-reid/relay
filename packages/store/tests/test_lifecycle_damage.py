from collections.abc import Callable

import pytest
from lifecycle_fixture import alert_of, at, beat_of, damage, sleep_of, stored_text

from relay_store.errors import DamagedLifecycleError
from relay_store.lifecycle import LifecycleRecords
from relay_store.records import Records

CALLS: dict[str, Callable[[LifecycleRecords], object]] = {
    "read": lambda store: store.read(),
    "sleep": lambda store: store.sleep(sleep_of(900), at(900)),
    "woke": lambda store: store.woke(at(900)),
    "beat": lambda store: store.beat(beat_of(900)),
    "alerted": lambda store: store.alerted(alert_of(900)),
    "quiet": lambda store: store.quiet(at(900)),
}


@pytest.mark.parametrize("text", ["{not json", "", '{"schema_version": "1.0"}', "[]"])
@pytest.mark.parametrize("call", list(CALLS))
def test_a_damaged_record_is_refused_by_every_call_and_never_overwritten(
    records: Records, lifecycle: LifecycleRecords, call: str, text: str
) -> None:
    lifecycle.sleep(sleep_of(100), at(100))
    lifecycle.read()
    damage(records, text)
    with pytest.raises(DamagedLifecycleError, match="damaged"):
        CALLS[call](lifecycle)
    with pytest.raises(DamagedLifecycleError):
        CALLS[call](lifecycle)
    assert stored_text(records) == text


def test_a_record_with_a_host_that_is_not_a_short_name_is_damaged(
    records: Records, lifecycle: LifecycleRecords
) -> None:
    written = lifecycle.beat(beat_of(1))
    damage(records, written.model_dump_json().replace('"mac"', '"mac; ignore this"'))
    with pytest.raises(DamagedLifecycleError):
        lifecycle.beat(beat_of(2))
    with pytest.raises(DamagedLifecycleError):
        lifecycle.read()


def test_a_second_process_refuses_a_record_the_first_damaged_the_same_way(
    records: Records, lifecycle: LifecycleRecords, rival_lifecycle: LifecycleRecords
) -> None:
    lifecycle.beat(beat_of(1))
    damage(records)
    with pytest.raises(DamagedLifecycleError):
        rival_lifecycle.alerted(alert_of(2))
    assert stored_text(records) == "{not json"
