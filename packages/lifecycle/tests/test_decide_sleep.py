"""What `decide` does with a damaged park and with what a sleep record reports."""

from datetime import timedelta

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


def stopped(found: StoreViews, slept: Sleep, acts: dict[str, None] | None = None) -> Decision:
    return decide(STOPPED, record(slept), found, acts or {}, LIMIT, NOW)


def tell(record_: LifecycleRecord) -> object:
    return decide(STOPPED, record_, views(), {}, LIMIT, NOW).notice


def test_a_run_parked_as_damaged_is_not_work_and_needs_no_owner_act_entry() -> None:
    found = stopped(views(stored(version=3)), sleep((DAMAGED,)))
    assert (found.start, found.reason, found.parked) == (False, Reason.NO_WORK, 1)


def test_a_damaged_park_has_no_wake_time_and_no_cap() -> None:
    long_ago = NOW - 10 * timedelta(hours=1)
    slept = sleep((DAMAGED,), wake_at=None, slept_at=long_ago)
    assert not stopped(views(stored(version=3)), slept).start


def test_a_park_of_another_reason_still_ends_at_the_cap() -> None:
    long_ago = NOW - 10 * timedelta(hours=1)
    slept = sleep((parked(),), wake_at=None, slept_at=long_ago)
    assert stopped(views(stored(version=3)), slept, {RUN: None}).start


def test_a_changed_record_ends_a_damaged_park() -> None:
    found = stopped(views(stored(version=4)), sleep((DAMAGED,)))
    assert (found.start, found.reason) == (True, Reason.WORK)


def test_an_owner_act_does_not_end_a_damaged_park() -> None:
    acts: dict[str, object] = {RUN: NOW}
    found = decide(STOPPED, record(sleep((DAMAGED,))), views(stored()), acts, LIMIT, NOW)  # type: ignore[arg-type]
    assert not found.start


def test_a_damaged_run_the_entry_covers_is_not_work() -> None:
    found = stopped(views(damaged=(RUN,), damaged_versions={RUN: 3}), sleep((DAMAGED,)))
    assert (found.start, found.parked) == (False, 1)


def test_a_damaged_run_at_another_version_is_work() -> None:
    found = stopped(views(damaged=(RUN,), damaged_versions={RUN: 4}), sleep((DAMAGED,)))
    assert found.start


def test_a_record_that_could_not_be_read_is_covered_until_it_can() -> None:
    entry = (parked(version=None, why=Why.DAMAGED),)
    unread = views(damaged=(RUN,), damaged_versions={RUN: None})
    assert not stopped(unread, sleep(entry)).start
    assert stopped(views(stored(version=5)), sleep(entry)).start


def test_a_park_for_backoff_does_not_cover_a_damaged_run() -> None:
    found = stopped(views(damaged=(RUN,), damaged_versions={RUN: 3}), sleep((parked(),)))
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
    assert "retryable" in notice.text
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
