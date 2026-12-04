"""What `decide` does with a damaged park and with what a sleep record reports."""

from datetime import datetime, timedelta

import pytest
from decide_fixture import (
    LIMIT,
    NOW,
    RUN,
    SLEPT,
    STOPPED,
    alert,
    parked,
    record,
    run_of,
    sleep,
    stored,
    views,
)

from relay_domain.lifecycle import SILENT_KEY, AlertKind, HostUpdate, LifecycleRecord, Sleep, Why
from relay_lifecycle.decide import Clear, Decision, Raise, Reason, Remember, State, decide
from relay_store.work_view import StoreViews

DAMAGED = parked(why=Why.DAMAGED)


def stopped(
    found: StoreViews, slept: Sleep, acts: dict[str, datetime | None] | None = None
) -> Decision:
    return decide(STOPPED, record(slept), found, acts or {}, LIMIT, NOW)


def tell(record_: LifecycleRecord) -> object:
    return decide(STOPPED, record_, views(), {}, LIMIT, NOW).notice


NONE: dict[str, datetime | None] = {RUN: None}


def test_a_run_parked_as_damaged_is_not_work() -> None:
    found = stopped(views(stored(version=3)), sleep((DAMAGED,)), NONE)
    assert (found.start, found.reason, found.parked) == (False, Reason.NO_WORK, 1)


def test_a_damaged_park_ignores_the_wake_time_and_the_hour_cap_and_ends_after_a_day() -> None:
    soon = sleep((DAMAGED,), wake_at=NOW + timedelta(minutes=1), slept_at=NOW - timedelta(hours=23))
    assert not stopped(views(stored(version=3)), soon, NONE).start
    late = sleep((DAMAGED,), wake_at=None, slept_at=NOW - timedelta(hours=25))
    assert stopped(views(stored(version=3)), late, NONE).start


def test_a_park_of_another_reason_still_ends_at_the_cap() -> None:
    long_ago = NOW - 10 * timedelta(hours=1)
    slept = sleep((parked(),), wake_at=None, slept_at=long_ago)
    assert stopped(views(stored(version=3)), slept, NONE).start


def test_a_changed_record_ends_a_damaged_park() -> None:
    found = stopped(views(stored(version=4)), sleep((DAMAGED,)), NONE)
    assert (found.start, found.reason) == (True, Reason.WORK)


def test_an_owner_act_ends_a_damaged_park() -> None:
    slept = sleep((DAMAGED,))
    assert stopped(views(stored()), slept, {RUN: SLEPT - timedelta(minutes=1)}).start is False
    assert stopped(views(stored()), slept, {RUN: SLEPT}).start
    damaged = views(damaged=(RUN,), damaged_versions={RUN: 3})
    assert stopped(damaged, slept, {RUN: SLEPT}).start


def test_a_damaged_run_with_no_act_entry_counts_as_acted_on() -> None:
    assert stopped(views(stored(version=3)), sleep((DAMAGED,)), {}).start


def test_a_damaged_run_the_entry_covers_is_not_work() -> None:
    found = stopped(views(damaged=(RUN,), damaged_versions={RUN: 3}), sleep((DAMAGED,)), NONE)
    assert (found.start, found.parked) == (False, 1)


def test_a_damaged_run_at_another_version_is_work() -> None:
    found = stopped(views(damaged=(RUN,), damaged_versions={RUN: 4}), sleep((DAMAGED,)), NONE)
    assert found.start


def test_a_record_that_could_not_be_read_is_covered_until_it_can() -> None:
    entry = (parked(version=None, why=Why.DAMAGED),)
    unread = views(damaged=(RUN,), damaged_versions={RUN: None})
    assert not stopped(unread, sleep(entry), NONE).start
    assert stopped(views(stored(version=5)), sleep(entry), NONE).start


def test_a_park_for_backoff_does_not_cover_a_damaged_run() -> None:
    found = stopped(views(damaged=(RUN,), damaged_versions={RUN: 3}), sleep((parked(),)), NONE)
    assert found.start


def test_a_damaged_run_that_is_not_parked_still_starts_the_machine() -> None:
    assert stopped(views(damaged=(RUN,), damaged_versions={RUN: 3}), sleep()).start


@pytest.mark.parametrize(
    ("update", "words"),
    [
        (HostUpdate.OS_FAILED, "operating system package update"),
        (HostUpdate.CODE_FAILED, "older release than the one you released"),
    ],
)
def test_a_failed_host_update_alerts_at_once_and_once(update: HostUpdate, words: str) -> None:
    slept = sleep(host_update=update)
    notice = tell(record(slept))
    assert isinstance(notice, Raise)
    assert notice.kind is AlertKind.UPDATE_FAILED
    assert words in notice.text
    held = alert(notice.kind, notice.key)
    assert tell(record(slept, alert=held)) is None


def test_one_unknown_host_update_is_remembered_and_never_told() -> None:
    notice = tell(record(sleep(host_update=HostUpdate.UNKNOWN)))
    assert isinstance(notice, Remember)
    assert notice.key.startswith(SILENT_KEY)
    held = alert(notice.kind, notice.key)
    assert held.silent
    assert tell(record(sleep(host_update=HostUpdate.UNKNOWN), alert=held)) is None


def test_two_unknown_host_updates_in_a_row_alert_once_and_a_third_stays_quiet() -> None:
    first = tell(record(sleep(host_update=HostUpdate.UNKNOWN, slept_at=SLEPT)))
    assert isinstance(first, Remember)
    memory = alert(first.kind, first.key)
    later = sleep(host_update=HostUpdate.UNKNOWN, slept_at=SLEPT + timedelta(hours=3), wake_at=None)
    second = tell(record(later, alert=memory))
    assert isinstance(second, Raise)
    assert second.kind is AlertKind.UPDATE_FAILED
    assert "last two boots" in second.text
    held = alert(second.kind, second.key)
    assert tell(record(later, alert=held)) is None
    after = sleep(host_update=HostUpdate.UNKNOWN, slept_at=SLEPT + timedelta(hours=6), wake_at=None)
    assert tell(record(after, alert=held)) is None


def test_the_alert_stays_while_the_machine_runs_and_clears_on_a_later_ok_record() -> None:
    notice = tell(record(sleep(host_update=HostUpdate.CODE_FAILED)))
    assert isinstance(notice, Raise)
    held = alert(notice.kind, notice.key)
    for state in (State.PENDING, State.RUNNING):
        found = decide(run_of(state), record(None, alert=held), None, {}, LIMIT, NOW)
        assert found.notice is None
    gone = tell(record(sleep(), alert=held))
    assert isinstance(gone, Clear)


def test_an_unknown_between_ok_records_is_forgotten() -> None:
    first = tell(record(sleep(host_update=HostUpdate.UNKNOWN)))
    assert isinstance(first, Remember)
    memory = alert(first.kind, first.key)
    assert isinstance(tell(record(sleep(), alert=memory)), Clear)


def test_dropped_notices_alert_once_with_the_count_and_clear_when_a_record_has_none() -> None:
    slept = sleep(dropped=3)
    notice = tell(record(slept))
    assert isinstance(notice, Raise)
    assert notice.kind is AlertKind.DROPPED_NOTICES
    assert "3 notices" in notice.text
    assert "tried again" in notice.text
    assert "refused" in notice.text
    held = alert(notice.kind, notice.key)
    assert tell(record(slept, alert=held)) is None
    assert isinstance(tell(record(sleep(), alert=held)), Clear)


def test_one_dropped_notice_is_told_in_the_singular() -> None:
    notice = tell(record(sleep(dropped=1)))
    assert isinstance(notice, Raise)
    assert "1 notice " in notice.text


def test_a_failed_update_and_dropped_notices_are_one_alert() -> None:
    notice = tell(record(sleep(host_update=HostUpdate.OS_FAILED, dropped=2)))
    assert isinstance(notice, Raise)
    assert notice.kind is AlertKind.UPDATE_FAILED
    assert "operating system" in notice.text
    assert "2 notices" in notice.text


def test_old_sleep_records_without_the_new_fields_load() -> None:
    old = sleep().model_dump(mode="json", exclude={"dropped_notices"})
    assert "dropped_notices" not in old
    assert Sleep.model_validate(old).dropped_notices == 0
    assert "dropped_notices" not in sleep().model_dump_json()
    assert '"dropped_notices":2' in sleep(dropped=2).model_dump_json()


@pytest.mark.parametrize("update", list(HostUpdate))
@pytest.mark.parametrize("held", [(), (DAMAGED,), (parked(),)])
def test_the_dropped_notices_kind_is_only_written_for_a_record_that_carries_the_count(
    update: HostUpdate, held: tuple[object, ...]
) -> None:
    quiet = tell(record(sleep(held, host_update=update)))  # type: ignore[arg-type]
    assert not (isinstance(quiet, Raise) and quiet.kind is AlertKind.DROPPED_NOTICES)
    loud = tell(record(sleep(held, host_update=update, dropped=1)))  # type: ignore[arg-type]
    assert isinstance(loud, Raise)
