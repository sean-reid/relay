"""A whole tick over a real store: a damaged park, and the alerts a sleep record calls for."""

from datetime import UTC, datetime, timedelta

from control_fixture import damage_store_control

from records_fixture import OWNER, damage, damage_run, make_task, move
from relay_domain.control import Wanted
from relay_domain.lifecycle import AlertKind, HostUpdate, Parked, Sleep, Why
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.states import RunState, TaskState
from relay_domain.work import MONTH_ACTOR
from relay_domain.worker_status import worker_status
from rig_fixture import Rig

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def slept(rig: Rig, at: datetime, parked: tuple[Parked, ...] = (), **fields: object) -> Sleep:
    found = Sleep.model_validate(
        {
            "slept_at": at,
            "wake_at": None,
            "cutover_at": at - timedelta(days=1),
            "parked": parked,
            "release": "v1.0.0",
            "limit_usd": "40.00",
            "status": 10,
            "host_update": HostUpdate.OK,
        }
        | fields
    )
    rig.store.lifecycle.woke(at)
    rig.store.lifecycle.sleep(found, at)
    return found


def stopped_tick(rig: Rig, now: datetime | None = None, start: bool = False) -> dict[str, object]:
    rig.parameters()
    rig.instance("stopped", rig.now - timedelta(days=1))
    if start:
        rig.start_accepted()
    return rig.tick(now or rig.now)


def test_a_run_parked_as_damaged_starts_nothing_until_its_record_changes(rig: Rig) -> None:
    run_id = rig.submit()
    version = rig.store.records.run(run_id).version
    at = rig.now - timedelta(hours=2)
    slept(rig, at, (Parked(run_id=run_id, version=version, why=Why.DAMAGED),))
    found = stopped_tick(rig)
    assert (found["start"], found["parked"], found["reason"]) == (False, 1, "no_work")
    assert rig.messages() == []
    move(rig.store.records, rig.store.records.run(run_id), RunState.RUNNING)
    found = stopped_tick(rig, start=True)
    assert (found["start"], found["parked"]) == (True, 0)


def test_a_damaged_park_ends_after_a_day_and_when_the_owner_acts(rig: Rig) -> None:
    run_id = rig.submit()
    version = rig.store.records.run(run_id).version
    entry = (Parked(run_id=run_id, version=version, why=Why.DAMAGED),)
    slept(rig, rig.now - timedelta(hours=25), entry)
    found = stopped_tick(rig, start=True)
    assert (found["start"], found["parked"]) == (True, 0)
    slept(rig, rig.now - timedelta(hours=2), entry)
    assert stopped_tick(rig)["parked"] == 1
    rig.store.control.request(run_id, Wanted.CANCELLED, OWNER, rig.now - timedelta(minutes=1))
    found = stopped_tick(rig, start=True)
    assert (found["start"], found["parked"]) == (True, 0)


def with_damaged_question(rig: Rig) -> tuple[str, int]:
    run_id = rig.submit()
    records = rig.store.records
    task = make_task(records, run_id)
    ready = move(records, task, TaskState.READY)
    move(records, ready, TaskState.BLOCKED, 2)
    question = raised(
        AskedQuestion(kind=QuestionKind.OTHER, text="Which one?", choices=("A", "B")),
        run_id=run_id,
        task_id=task.task_id,
        attempt_id=f"{task.task_id}-1",
        number=1,
        position=1,
        asked_by=Asker.WORKER,
        at=T0,
    )
    records.ask([question])
    damage(records, question)
    assert records.damaged_questions(run_id)
    return run_id, records.run(run_id).version


def test_a_damaged_question_is_not_an_act_on_a_run_parked_as_damaged(rig: Rig) -> None:
    run_id, version = with_damaged_question(rig)
    slept(
        rig,
        rig.now - timedelta(hours=2),
        (Parked(run_id=run_id, version=version, why=Why.DAMAGED),),
    )
    for minutes in (0, 5, 10):
        found = stopped_tick(rig, rig.now + timedelta(minutes=minutes))
        assert (found["start"], found["parked"]) == (False, 1)
    cancel = rig.now - timedelta(minutes=1)
    rig.store.control.request(run_id, Wanted.CANCELLED, OWNER, cancel)
    assert stopped_tick(rig, start=True)["start"] is True


def test_a_damaged_question_is_still_an_act_on_a_run_parked_for_another_reason(rig: Rig) -> None:
    run_id, version = with_damaged_question(rig)
    slept(
        rig,
        rig.now - timedelta(minutes=30),
        (Parked(run_id=run_id, version=version, why=Why.HOLD),),
    )
    assert stopped_tick(rig, start=True)["start"] is True


def test_a_damaged_store_wide_record_does_not_end_a_damaged_park(
    rig: Rig,
) -> None:
    run_id = rig.submit()
    version = rig.store.records.run(run_id).version
    rig.store.control.set_store(True, MONTH_ACTOR, T0)
    rig.store.control.set_store(False, MONTH_ACTOR, T0 + timedelta(minutes=1))
    damage_store_control(rig.store.records)
    slept(
        rig,
        rig.now - timedelta(hours=2),
        (Parked(run_id=run_id, version=version, why=Why.DAMAGED),),
    )
    for minutes in (0, 5):
        assert stopped_tick(rig, rig.now + timedelta(minutes=minutes))["start"] is False


def test_an_unreadable_run_record_is_named_by_the_listing_and_parked_until_it_is_repaired(
    rig: Rig,
) -> None:
    run_id = rig.submit()
    damage_run(rig.store.records, run_id)
    entry = (Parked(run_id=run_id, version=None, why=Why.DAMAGED),)
    found = stopped_tick(rig, start=True)
    assert (found["start"], found["damaged"], found["listed"]) == (True, 1, True)
    slept(rig, rig.now - timedelta(hours=2), entry)
    found = stopped_tick(rig)
    assert (found["start"], found["parked"]) == (False, 1)


def test_a_failed_host_update_alerts_at_once_and_only_once(rig: Rig) -> None:
    slept(rig, rig.now - timedelta(minutes=30), host_update=HostUpdate.CODE_FAILED)
    rig.message()
    found = stopped_tick(rig)
    assert found["notice"] == "raise update_failed"
    (text,) = rig.messages()
    assert "code update did not finish" in text
    held = rig.alert()
    assert held is not None
    assert held.kind is AlertKind.UPDATE_FAILED
    assert stopped_tick(rig, rig.now + timedelta(minutes=5))["notice"] is None
    assert rig.messages() == []


def test_one_unknown_host_update_tells_nothing_and_two_in_a_row_tell_once(rig: Rig) -> None:
    first = rig.now - timedelta(hours=5)
    slept(rig, first, host_update=HostUpdate.UNKNOWN)
    assert stopped_tick(rig)["notice"] == "remember"
    assert rig.messages() == []
    record = rig.store.lifecycle.read()
    assert record is not None
    assert record.alert is not None
    assert record.alert.silent
    assert worker_status(record, None, rig.now).alert is None
    assert stopped_tick(rig, rig.now + timedelta(minutes=5))["notice"] is None
    rig.parameters()
    rig.instance("running", rig.now)
    assert rig.tick(rig.now + timedelta(minutes=10))["notice"] is None
    assert rig.alert() is not None
    slept(rig, rig.now - timedelta(minutes=30), host_update=HostUpdate.UNKNOWN)
    rig.message()
    assert stopped_tick(rig)["notice"] == "raise update_failed"
    (text,) = rig.messages()
    assert "last two boots" in text
    assert stopped_tick(rig, rig.now + timedelta(minutes=5))["notice"] is None


def test_an_ok_record_clears_an_update_alert(rig: Rig) -> None:
    slept(rig, rig.now - timedelta(hours=2), host_update=HostUpdate.OS_FAILED)
    rig.message()
    stopped_tick(rig)
    assert rig.alert() is not None
    slept(rig, rig.now - timedelta(minutes=30))
    assert stopped_tick(rig)["notice"] == "clear"
    assert rig.alert() is None


def test_dropped_notices_alert_once_and_clear_on_a_record_with_none(rig: Rig) -> None:
    slept(rig, rig.now - timedelta(hours=2), dropped_notices=4)
    rig.message()
    found = stopped_tick(rig)
    assert found["notice"] == "raise dropped_notices"
    (text,) = rig.messages()
    assert "4 notices" in text
    assert "tried again" in text
    held = rig.alert()
    assert held is not None
    assert held.kind is AlertKind.DROPPED_NOTICES
    assert stopped_tick(rig, rig.now + timedelta(minutes=5))["notice"] is None
    assert rig.messages() == []
    slept(rig, rig.now - timedelta(minutes=30))
    assert stopped_tick(rig)["notice"] == "clear"
    assert rig.alert() is None


def test_a_sleep_record_written_without_the_count_loads_in_the_real_store(rig: Rig) -> None:
    at = rig.now - timedelta(minutes=30)
    slept(rig, at)
    stored = rig.store.lifecycle.read()
    assert stored is not None
    assert stored.sleep is not None
    assert stored.sleep.dropped_notices == 0
    assert stopped_tick(rig)["notice"] is None
