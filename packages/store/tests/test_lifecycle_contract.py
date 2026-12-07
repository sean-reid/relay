import pytest
from lifecycle_fixture import alert_of, at, beat_of, damage_start, delete, sleep_of

from relay_store.errors import LifecycleTimeError
from relay_store.lifecycle import LifecycleRecords
from relay_store.loop_lock import CLOCK_SKEW
from relay_store.records import Records


def test_a_store_with_nothing_written_reads_none(lifecycle: LifecycleRecords) -> None:
    assert lifecycle.read() is None


def test_a_sleep_is_stored_at_version_zero_and_read_back(lifecycle: LifecycleRecords) -> None:
    slept = lifecycle.sleep(sleep_of(100), at(100))
    assert (slept.version, slept.written_at, slept.sleep) == (0, at(100), sleep_of(100))
    assert (slept.beat, slept.alert) == (None, None)
    assert lifecycle.read() == slept


def test_waking_clears_the_sleep_and_the_beat_and_keeps_the_alert(
    lifecycle: LifecycleRecords,
) -> None:
    lifecycle.sleep(sleep_of(100), at(100))
    lifecycle.beat(beat_of(110))
    lifecycle.alerted(alert_of(120))
    woke = lifecycle.woke(at(130))
    assert (woke.sleep, woke.beat) == (None, None)
    assert woke.alert == alert_of(120)
    assert lifecycle.read() == woke


def test_waking_with_nothing_written_stores_an_empty_record(lifecycle: LifecycleRecords) -> None:
    woke = lifecycle.woke(at(1))
    assert (woke.version, woke.sleep, woke.beat, woke.alert) == (0, None, None, None)


def test_a_beat_keeps_the_sleep_and_the_alert(lifecycle: LifecycleRecords) -> None:
    lifecycle.sleep(sleep_of(100), at(100))
    lifecycle.alerted(alert_of(110))
    beaten = lifecycle.beat(beat_of(120))
    assert (beaten.sleep, beaten.beat, beaten.alert) == (sleep_of(100), beat_of(120), alert_of(110))


def test_a_beat_replaces_the_last_beat(lifecycle: LifecycleRecords) -> None:
    lifecycle.beat(beat_of(10, "carry"))
    assert lifecycle.beat(beat_of(70, None)).beat == beat_of(70, None)


def test_an_alert_is_kept_by_a_sleep_and_cleared_by_quiet(lifecycle: LifecycleRecords) -> None:
    lifecycle.alerted(alert_of(10))
    slept = lifecycle.sleep(sleep_of(20), at(20))
    assert slept.alert == alert_of(10)
    quiet = lifecycle.quiet(at(30))
    assert (quiet.alert, quiet.sleep) == (None, sleep_of(20))


def test_each_write_adds_one_to_the_version_and_keeps_the_other_parts(
    lifecycle: LifecycleRecords,
) -> None:
    writes = [
        lifecycle.sleep(sleep_of(10), at(10)),
        lifecycle.beat(beat_of(20)),
        lifecycle.alerted(alert_of(30)),
        lifecycle.quiet(at(40)),
        lifecycle.woke(at(50)),
        lifecycle.beat(beat_of(60)),
    ]
    assert writes[3].beat == beat_of(20)
    assert [record.version for record in writes] == [0, 1, 2, 3, 4, 5]
    assert [record.written_at for record in writes] == [at(s) for s in (10, 20, 30, 40, 50, 60)]
    assert lifecycle.read() == writes[-1]


def test_a_second_process_sees_what_the_first_wrote(
    lifecycle: LifecycleRecords, rival_lifecycle: LifecycleRecords
) -> None:
    lifecycle.sleep(sleep_of(10), at(10))
    assert rival_lifecycle.read() == lifecycle.read()
    rival_lifecycle.alerted(alert_of(20))
    assert lifecycle.beat(beat_of(30)).alert == alert_of(20)


@pytest.mark.parametrize("write", ["sleep", "beat", "alerted", "quiet"])
def test_a_write_dated_before_the_record_by_more_than_the_bound_is_refused(
    lifecycle: LifecycleRecords, write: str
) -> None:
    first = lifecycle.beat(beat_of(1000))
    behind = 1000 - CLOCK_SKEW.total_seconds() - 1
    calls = {
        "sleep": lambda: lifecycle.sleep(sleep_of(behind), at(behind)),
        "beat": lambda: lifecycle.beat(beat_of(behind)),
        "alerted": lambda: lifecycle.alerted(alert_of(behind)),
        "quiet": lambda: lifecycle.quiet(at(behind)),
    }
    with pytest.raises(LifecycleTimeError):
        calls[write]()
    assert lifecycle.read() == first


def test_a_write_inside_the_bound_lands_and_the_write_time_does_not_move_back(
    lifecycle: LifecycleRecords,
) -> None:
    lifecycle.beat(beat_of(1000))
    edge = 1000 - CLOCK_SKEW.total_seconds()
    inside = lifecycle.beat(beat_of(edge))
    assert inside.version == 1
    assert inside.written_at == at(1000)
    assert inside.beat == beat_of(edge)


def test_a_record_written_a_day_ahead_is_recovered_by_the_loop_starting(
    lifecycle: LifecycleRecords,
) -> None:
    lifecycle.alerted(alert_of(1))
    ahead = lifecycle.beat(beat_of(86400))
    assert ahead.written_at == at(86400)
    with pytest.raises(LifecycleTimeError):
        lifecycle.beat(beat_of(100))
    woke = lifecycle.woke(at(100))
    assert (woke.written_at, woke.beat, woke.alert) == (at(100), None, alert_of(1))
    assert lifecycle.beat(beat_of(160)).written_at == at(160)
    assert lifecycle.beat(beat_of(220)).version == woke.version + 2


def test_a_record_deleted_to_recover_is_written_again_from_version_zero(
    records: Records, lifecycle: LifecycleRecords
) -> None:
    lifecycle.beat(beat_of(86400))
    delete(records)
    assert lifecycle.read() is None
    assert lifecycle.beat(beat_of(100)).version == 0


def test_a_cached_far_ahead_record_is_dropped_when_the_item_was_deleted(
    records: Records, lifecycle: LifecycleRecords
) -> None:
    lifecycle.beat(beat_of(86400))
    delete(records)
    written = lifecycle.beat(beat_of(100))
    assert (written.version, written.written_at) == (0, at(100))


def test_a_sleep_is_dated_within_the_bound_of_the_call(lifecycle: LifecycleRecords) -> None:
    skew = CLOCK_SKEW.total_seconds()
    with pytest.raises(LifecycleTimeError):
        lifecycle.sleep(sleep_of(86400 + 100), at(100))
    with pytest.raises(LifecycleTimeError):
        lifecycle.sleep(sleep_of(100 + skew + 1), at(100))
    with pytest.raises(LifecycleTimeError):
        lifecycle.sleep(sleep_of(100 - skew - 1), at(100))
    assert lifecycle.read() is None
    assert lifecycle.sleep(sleep_of(100 + skew), at(100)).version == 0
    assert lifecycle.sleep(sleep_of(100 - skew), at(100)).version == 1


def test_five_hundred_parked_runs_with_the_longest_ids_fit_the_item(
    lifecycle: LifecycleRecords,
) -> None:
    slept = lifecycle.sleep(sleep_of(10, runs=500), at(10))
    assert slept.sleep is not None
    assert {len(parked.run_id) for parked in slept.sleep.parked} == {64}
    assert lifecycle.read() == slept


def test_a_store_with_no_start_requested_reads_none(lifecycle: LifecycleRecords) -> None:
    assert lifecycle.requested_start() is None


def test_a_start_request_is_read_back_and_replaced_by_the_next(
    lifecycle: LifecycleRecords,
) -> None:
    lifecycle.start_requested(at(100))
    found = lifecycle.requested_start()
    assert found is not None
    assert found.requested_at == at(100)
    lifecycle.start_requested(at(400))
    found = lifecycle.requested_start()
    assert found is not None
    assert found.requested_at == at(400)


def test_a_start_request_and_the_lifecycle_record_leave_each_other_alone(
    records: Records, lifecycle: LifecycleRecords
) -> None:
    assert lifecycle.read() is None
    lifecycle.start_requested(at(50))
    assert lifecycle.read() is None
    slept = lifecycle.sleep(sleep_of(100), at(100))
    lifecycle.woke(at(130))
    found = lifecycle.requested_start()
    assert found is not None
    assert found.requested_at == at(50)
    assert slept.version == 0
    delete(records)
    assert lifecycle.requested_start() == found


@pytest.mark.parametrize("text", ["{not json", "{}", '{"schema_version": "1.0"}', ""])
def test_a_start_request_that_does_not_load_reads_none_and_is_replaced_by_the_next(
    records: Records, lifecycle: LifecycleRecords, text: str
) -> None:
    lifecycle.start_requested(at(10))
    damage_start(records, text)
    assert lifecycle.requested_start() is None
    lifecycle.start_requested(at(20))
    found = lifecycle.requested_start()
    assert found is not None
    assert found.requested_at == at(20)
