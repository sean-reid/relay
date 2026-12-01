"""`decide` as a table: no AWS, no store, only the facts it is handed."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from relay_domain.choice import RunView
from relay_domain.lifecycle import (
    Alert,
    AlertKind,
    Beat,
    HostUpdate,
    LifecycleRecord,
    Parked,
    Sleep,
    Why,
)
from relay_domain.states import RunState
from relay_domain.work import NOT_HELD, Month
from relay_lifecycle.decide import (
    BEAT_WITHIN,
    PARK_CAP,
    RUNNING_FOR,
    START_AHEAD,
    Clear,
    Instance,
    Raise,
    Reason,
    State,
    decide,
    failed_start,
    needs_views,
    parse_limit,
)
from relay_store.work_view import StoredView, StoreViews

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SLEPT = NOW - timedelta(minutes=30)
WAKE = NOW + timedelta(minutes=30)
RUN = "1" * 64
OTHER = "2" * 64
LIMIT = Decimal("40.00")


def stored(run_id: str = RUN, version: int = 3, view: RunView | None = None) -> StoredView:
    return StoredView(run_id, version, view or RunView(RunState.RUNNING))


def views(*runs: StoredView, month: Month = NOT_HELD, **rest: object) -> StoreViews:
    return StoreViews(tuple(runs), month, **rest)  # type: ignore[arg-type]


def sleep(
    parked: tuple[Parked, ...] = (),
    wake_at: datetime | None = WAKE,
    slept_at: datetime = SLEPT,
    limit: str = "40.00",
) -> Sleep:
    return Sleep(
        slept_at=slept_at,
        wake_at=wake_at,
        cutover_at=slept_at - timedelta(hours=1),
        parked=parked,
        release="v1.0.0",
        limit_usd=limit,
        status=0,
        host_update=HostUpdate.OK,
    )


def parked(run_id: str = RUN, version: int = 3) -> Parked:
    return Parked(run_id=run_id, version=version, why=Why.BACKOFF)


def record(
    sleep_part: Sleep | None = None,
    beat_at: datetime | None = None,
    alert: Alert | None = None,
) -> LifecycleRecord:
    beat = None
    if beat_at is not None:
        beat = Beat(at=beat_at, host="relay", started_at=beat_at, cycle=1)
    return LifecycleRecord(
        schema_version="1.0",
        version=0,
        sleep=sleep_part,
        beat=beat,
        alert=alert,
        written_at=SLEPT,
    )


def alert(kind: AlertKind, key: str) -> Alert:
    return Alert(kind=kind, at=SLEPT, key=key)


STOPPED = Instance(State.STOPPED, NOW - timedelta(days=1))


def run_of(state: State, minutes_up: float = 60) -> Instance:
    return Instance(state, NOW - timedelta(minutes=minutes_up))


@pytest.mark.parametrize(
    ("state", "start", "reason"),
    [
        (State.PENDING, False, Reason.UP),
        (State.RUNNING, False, Reason.UP),
        (State.STOPPING, False, Reason.STOPPING),
        (State.STOPPED, True, Reason.WORK),
        (State.SHUTTING_DOWN, False, Reason.UNSTARTABLE),
        (State.TERMINATED, False, Reason.UNSTARTABLE),
        (State.NONE, False, Reason.UNSTARTABLE),
    ],
)
def test_every_instance_state_with_work_waiting(state: State, start: bool, reason: Reason) -> None:
    found = decide(run_of(state), record(sleep()), views(stored()), {}, LIMIT, NOW)
    assert (found.start, found.reason) == (start, reason)


@pytest.mark.parametrize("state", [State.PENDING, State.RUNNING, State.STOPPING])
def test_only_a_stopped_machine_is_ever_started(state: State) -> None:
    assert not decide(run_of(state, 5), record(sleep()), views(stored()), {}, LIMIT, NOW).start


@pytest.mark.parametrize(
    ("state", "key"),
    [
        (State.SHUTTING_DOWN, "start_failed:shutting-down"),
        (State.TERMINATED, "start_failed:terminated"),
        (State.NONE, "start_failed:none"),
    ],
)
def test_a_machine_that_cannot_start_raises_start_failed_once(state: State, key: str) -> None:
    first = decide(run_of(state), record(sleep()), None, {}, LIMIT, NOW)
    assert isinstance(first.notice, Raise)
    assert (first.notice.kind, first.notice.key) == (AlertKind.START_FAILED, key)
    held = record(sleep(), alert=alert(AlertKind.START_FAILED, key))
    assert decide(run_of(state), held, None, {}, LIMIT, NOW).notice is None


@pytest.mark.parametrize(
    ("wait", "starts"),
    [
        (timedelta(0), True),
        (timedelta(minutes=3), True),
        (START_AHEAD, True),
        (timedelta(minutes=10), False),
    ],
)
def test_work_due_now_or_within_the_lead_starts_the_machine(wait: timedelta, starts: bool) -> None:
    waiting = RunView(RunState.RUNNING, carry_held_until=NOW + wait if wait else None)
    held = Month(True, NOW + wait)
    found = decide(
        STOPPED, record(sleep()), views(stored(view=waiting), month=held), {}, LIMIT, NOW
    )
    assert found.start is starts
    assert found.reason is (Reason.WORK if starts else Reason.NO_WORK)


def test_no_work_does_not_start() -> None:
    idle = RunView(RunState.PAUSED)
    found = decide(STOPPED, record(sleep()), views(stored(view=idle)), {}, LIMIT, NOW)
    assert (found.start, found.reason) == (False, Reason.NO_WORK)
    assert not decide(STOPPED, record(sleep()), views(), {}, LIMIT, NOW).start


@pytest.mark.parametrize(
    "found",
    [
        views(stored(), listed=False),
        views(damaged=("3" * 64,)),
    ],
)
def test_an_unreadable_store_is_work(found: StoreViews) -> None:
    assert decide(STOPPED, record(sleep(parked=(parked(),))), found, {RUN: None}, LIMIT, NOW).start


def test_a_damaged_run_is_work_even_when_every_other_run_is_parked() -> None:
    found = views(stored(), damaged=(OTHER,))
    got = decide(STOPPED, record(sleep(parked=(parked(),))), found, {RUN: None}, LIMIT, NOW)
    assert got.start
    assert got.parked == 1


@pytest.mark.parametrize(
    ("case", "wake", "act", "version", "slept", "parks"),
    [
        ("still parked", NOW + timedelta(hours=1), None, 3, SLEPT, True),
        (
            "act before the sleep",
            NOW + timedelta(hours=1),
            SLEPT - timedelta(seconds=1),
            3,
            SLEPT,
            True,
        ),
        ("wake time passed", NOW - timedelta(minutes=1), None, 3, SLEPT, False),
        ("wake time inside the lead", NOW + timedelta(minutes=3), None, 3, SLEPT, False),
        ("wake time beyond the lead", NOW + timedelta(minutes=5), None, 3, SLEPT, True),
        ("owner acted at the sleep", NOW + timedelta(hours=1), SLEPT, 3, SLEPT, False),
        ("owner acted after the sleep", NOW + timedelta(hours=1), NOW, 3, SLEPT, False),
        ("version changed", NOW + timedelta(hours=1), None, 4, SLEPT, False),
        ("past the cap", None, None, 3, NOW - PARK_CAP - timedelta(minutes=1), False),
        ("cap inside the lead", None, None, 3, NOW - PARK_CAP + timedelta(minutes=3), False),
        ("no wake time, inside the cap", None, None, 3, SLEPT, True),
    ],
)
def test_a_parked_run_is_not_work_while_it_stays_parked(
    case: str,
    wake: datetime | None,
    act: datetime | None,
    version: int,
    slept: datetime,
    parks: bool,
) -> None:
    held = record(sleep(parked=(parked(),), wake_at=wake, slept_at=slept))
    found = decide(STOPPED, held, views(stored(version=version)), {RUN: act}, LIMIT, NOW)
    assert found.start is not parks, case
    assert found.parked == (1 if parks else 0)


def test_a_run_with_no_recorded_act_is_not_parked() -> None:
    held = record(sleep(parked=(parked(),)))
    assert decide(STOPPED, held, views(stored()), {}, LIMIT, NOW).start


def test_a_run_the_sleep_did_not_park_is_work() -> None:
    held = record(sleep(parked=(parked(OTHER),)))
    found = decide(
        STOPPED, held, views(stored(), stored(OTHER)), {OTHER: None, RUN: None}, LIMIT, NOW
    )
    assert found.start
    assert found.parked == 1


def test_parking_removes_runs_before_asking_what_is_due() -> None:
    held = record(sleep(parked=(parked(), parked(OTHER))))
    both = views(stored(), stored(OTHER))
    found = decide(STOPPED, held, both, {RUN: None, OTHER: None}, LIMIT, NOW)
    assert (found.start, found.parked) == (False, 2)
    assert found.reason is Reason.NO_WORK


def test_the_cutover_is_the_sleep_records() -> None:
    needs_the_request = RunView(
        RunState.PUBLISHING, automatic=True, reached_publishing=SLEPT - timedelta(hours=2)
    )
    before = decide(STOPPED, record(sleep()), views(stored(view=needs_the_request)), {}, LIMIT, NOW)
    assert not before.start
    after = RunView(RunState.PUBLISHING, automatic=True, reached_publishing=SLEPT)
    assert decide(STOPPED, record(sleep()), views(stored(view=after)), {}, LIMIT, NOW).start


def test_with_no_sleep_record_the_cutover_is_now_and_nothing_is_parked() -> None:
    publishing = RunView(
        RunState.PUBLISHING, automatic=True, reached_publishing=NOW - timedelta(hours=1)
    )
    assert not decide(STOPPED, None, views(stored(view=publishing)), {}, LIMIT, NOW).start
    assert decide(STOPPED, None, views(stored()), {}, LIMIT, NOW).start
    assert decide(STOPPED, record(None), views(stored()), {}, LIMIT, NOW).start


HELD = Month(True, NOW + timedelta(days=10))


@pytest.mark.parametrize(
    ("limit", "month", "slept_limit", "starts"),
    [
        (Decimal("60.00"), HELD, "40.00", True),
        (Decimal("40"), HELD, "40.00", False),
        (Decimal("60.00"), NOT_HELD, "40.00", False),
        (None, HELD, "40.00", False),
    ],
)
def test_a_raised_limit_wakes_a_store_held_for_the_month(
    limit: Decimal | None, month: Month, slept_limit: str, starts: bool
) -> None:
    held = record(sleep(parked=(parked(),), limit=slept_limit))
    found = decide(STOPPED, held, views(stored(), month=month), {RUN: None}, limit, NOW)
    assert found.start is starts


def test_a_month_hold_with_the_same_limit_waits_for_the_month_end() -> None:
    carry = stored(view=RunView(RunState.RUNNING))
    held = record(sleep(limit="40.00"))
    found = decide(STOPPED, held, views(carry, month=HELD), {}, LIMIT, NOW)
    assert (found.start, found.reason) == (False, Reason.NO_WORK)
    raised = decide(STOPPED, held, views(carry, month=HELD), {}, Decimal("50"), NOW)
    assert (raised.start, raised.reason) == (True, Reason.MONTH_LIMIT)


def test_a_limit_change_is_ignored_without_a_sleep_record() -> None:
    carry = stored(view=RunView(RunState.RUNNING))
    found = decide(STOPPED, None, views(carry, month=HELD), {}, Decimal("50"), NOW)
    assert not found.start


@pytest.mark.parametrize(
    ("text", "figure"),
    [
        ("40.00", Decimal("40.00")),
        (" 5 ", Decimal(5)),
        ("", None),
        (None, None),
        ("lots", None),
        ("NaN", None),
    ],
)
def test_the_limit_parameter(text: str | None, figure: Decimal | None) -> None:
    assert parse_limit(text) == figure


SILENT = Instance(State.RUNNING, NOW - RUNNING_FOR - timedelta(minutes=1))
KEY = f"no_heartbeat:{SILENT.launched_at:%Y%m%dT%H%M%SZ}"


def test_a_running_machine_with_work_and_no_beat_raises_once() -> None:
    first = decide(SILENT, record(sleep()), views(stored()), {}, LIMIT, NOW)
    assert (first.start, first.reason) == (False, Reason.UP)
    assert isinstance(first.notice, Raise)
    assert (first.notice.kind, first.notice.key) == (AlertKind.NO_HEARTBEAT, KEY)
    held = record(sleep(), alert=alert(AlertKind.NO_HEARTBEAT, KEY))
    assert decide(SILENT, held, views(stored()), {}, LIMIT, NOW).notice is None


def test_a_beat_older_than_ten_minutes_is_no_beat() -> None:
    stale = record(beat_at=NOW - BEAT_WITHIN - timedelta(seconds=1))
    assert isinstance(decide(SILENT, stale, views(stored()), {}, LIMIT, NOW).notice, Raise)


def test_a_beat_ten_minutes_old_is_fresh_and_clears_the_alert() -> None:
    fresh = record(beat_at=NOW - BEAT_WITHIN, alert=alert(AlertKind.NO_HEARTBEAT, KEY))
    assert not needs_views(SILENT, fresh, NOW)
    found = decide(SILENT, fresh, None, {}, LIMIT, NOW)
    assert found.notice == Clear()


def test_a_running_machine_with_a_fresh_beat_and_no_alert_says_nothing() -> None:
    assert decide(SILENT, record(beat_at=NOW), None, {}, LIMIT, NOW).notice is None


def test_a_machine_that_is_not_yet_twenty_minutes_old_cannot_alarm() -> None:
    young = Instance(State.RUNNING, NOW - RUNNING_FOR)
    assert not needs_views(young, record(sleep()), NOW)
    assert decide(young, record(sleep()), None, {}, LIMIT, NOW).notice is None


def test_a_machine_asleep_because_idle_has_no_work_and_cannot_alarm() -> None:
    idle = views(stored(view=RunView(RunState.PAUSED)))
    assert decide(SILENT, record(sleep()), idle, {}, LIMIT, NOW).notice is None
    held = record(sleep(), alert=alert(AlertKind.NO_HEARTBEAT, KEY))
    assert decide(SILENT, held, idle, {}, LIMIT, NOW).notice == Clear()


def test_parked_runs_are_not_work_for_the_heartbeat_either() -> None:
    held = record(sleep(parked=(parked(),)))
    assert decide(SILENT, held, views(stored()), {RUN: None}, LIMIT, NOW).notice is None


def test_a_beat_is_not_needed_to_read_the_store_when_it_is_fresh() -> None:
    assert needs_views(SILENT, record(sleep()), NOW)
    assert needs_views(STOPPED, None, NOW)
    assert not needs_views(run_of(State.PENDING), None, NOW)
    assert not needs_views(run_of(State.STOPPING), None, NOW)


@pytest.mark.parametrize("state", [State.PENDING, State.RUNNING])
def test_a_machine_that_is_up_clears_a_start_failed_alert(state: State) -> None:
    held = record(sleep(), beat_at=NOW, alert=alert(AlertKind.START_FAILED, "start_failed:x"))
    assert decide(run_of(state, 5), held, None, {}, LIMIT, NOW).notice == Clear()


def test_a_stopping_machine_changes_nothing_and_says_so() -> None:
    held = record(sleep(), alert=alert(AlertKind.START_FAILED, "start_failed:x"))
    found = decide(run_of(State.STOPPING), held, None, {}, LIMIT, NOW)
    assert (found.start, found.reason, found.notice) == (False, Reason.STOPPING, None)


def test_a_stopped_machine_leaves_an_alert_for_the_start_to_clear() -> None:
    held = record(sleep(), alert=alert(AlertKind.START_FAILED, "start_failed:x"))
    assert decide(STOPPED, held, views(stored()), {}, LIMIT, NOW).notice is None


def test_a_failed_start_is_raised_once_per_code() -> None:
    first = failed_start(None, "UnauthorizedOperation", "relay worker could not be started.", NOW)
    assert first is not None
    assert first.key == "start_failed:UnauthorizedOperation"
    assert first.kind is AlertKind.START_FAILED
    held = record(alert=alert(AlertKind.START_FAILED, first.key))
    assert failed_start(held, "UnauthorizedOperation", "x", NOW) is None
    other = failed_start(held, "InsufficientInstanceCapacity", "x", NOW)
    assert other is not None
    assert other.key == "start_failed:InsufficientInstanceCapacity"


def test_a_naive_clock_is_refused() -> None:
    naive = NOW.replace(tzinfo=None)
    held = record(sleep(parked=(parked(),)))
    with pytest.raises(ValueError, match="timezone-aware"):
        decide(STOPPED, held, views(stored()), {RUN: None}, LIMIT, naive)


def test_a_stopped_machine_needs_the_views() -> None:
    with pytest.raises(AssertionError):
        decide(STOPPED, None, None, {}, LIMIT, NOW)


def test_a_listing_that_could_not_be_read_never_raises_no_heartbeat() -> None:
    found = decide(SILENT, record(sleep()), views(listed=False), {}, LIMIT, NOW)
    assert found.notice is None
    assert decide(SILENT, record(sleep()), views(damaged=(RUN,)), {}, LIMIT, NOW).notice is None


def test_a_running_machine_with_no_launch_time_cannot_alarm() -> None:
    unknown = Instance(State.RUNNING, None)
    assert decide(unknown, record(sleep()), views(stored()), {}, LIMIT, NOW).notice is None
