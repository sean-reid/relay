"""What a tick does when the work after a hung machine's stop is lost: a notice that did not go out,
a record that was not written, time that ran short, a record that is full or damaged."""

import json
from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from botocore.exceptions import ClientError
from hung_fixture import (
    LOST,
    MIN,
    add,
    asked,
    boot,
    owe,
    owing,
    running,
    sleep_record,
    stops,
    stored,
)

from relay_domain.lifecycle import Stopped
from relay_domain.owed_notices import Owed
from relay_domain.recoveries import Action, Recovery
from relay_lifecycle.hung import MAX_RESENDS
from relay_store.budget import request_budget
from relay_store.dynamo_items import n, s
from relay_store.dynamo_recoveries import DamagedRecoveriesError
from relay_store.errors import LifecycleRaceError, StoreUnavailableError
from rig_fixture import Rig


def hang(rig: Rig) -> tuple[datetime, datetime]:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    return hung, launched


def steps(rig: Rig) -> list[Action]:
    found = rig.store.recoveries.read()
    return [] if found is None else [e.action for e in found.entries]


def published(rig: Rig) -> int:
    """The publish calls made, the refused ones included."""
    return len([n for n, _ in rig.history if n == "Publish"])


def unwritable(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(entry: Recovery) -> None:
        raise StoreUnavailableError("the write was not confirmed")

    monkeypatch.setattr(rig.store.recoveries, "add", refuse)


def test_a_failed_notice_that_did_not_go_out_is_sent_before_it_is_recorded(rig: Rig) -> None:
    hung, launched = hang(rig)
    add(rig, launched, hung + 25 * MIN)
    add(rig, launched, hung + 41 * MIN, Action.FORCE)
    rig.parameters()
    rig.instance("stopping", launched)
    rig.message_failed()
    with pytest.raises(ClientError):
        rig.tick(hung + 57 * MIN)
    assert steps(rig) == [Action.STOP, Action.FORCE]

    found = running(rig, hung + 62 * MIN, launched, state="stopping", message=True)
    assert (found["recovery"], found["notice"]) == ("failed", "raise no_heartbeat")
    assert steps(rig) == [Action.STOP, Action.FORCE, Action.FAILED]
    assert running(rig, hung + 70 * MIN, launched, state="stopping")["recovery"] is None
    assert published(rig) == 2


def test_a_gave_up_notice_that_did_not_go_out_is_sent_before_it_is_recorded(rig: Rig) -> None:
    hung, launched = hang(rig)
    for hours in (9, 4):
        add(rig, hung - timedelta(hours=hours + 1), hung - timedelta(hours=hours))
    rig.parameters()
    rig.instance("running", launched)
    rig.ping(LOST, hung + MIN)
    rig.message_failed()
    with pytest.raises(ClientError):
        rig.tick(hung + 25 * MIN)
    assert Action.GAVE_UP not in steps(rig)

    lost = (LOST, hung + MIN)
    found = running(rig, hung + 30 * MIN, launched, ping=lost, message=True)
    assert (found["recovery"], found["notice"]) == ("gave_up", "raise no_heartbeat")
    assert steps(rig)[-1] is Action.GAVE_UP
    assert running(rig, hung + 35 * MIN, launched)["recovery"] is None
    assert published(rig) == 2


def test_a_notice_already_held_is_not_sent_again_but_its_step_is_recorded(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    hung, launched = hang(rig)
    add(rig, launched, hung + 25 * MIN)
    add(rig, launched, hung + 41 * MIN, Action.FORCE)
    unwritable(rig, monkeypatch)
    with pytest.raises(StoreUnavailableError):
        running(rig, hung + 57 * MIN, launched, state="stopping", message=True)
    monkeypatch.undo()
    assert steps(rig) == [Action.STOP, Action.FORCE]

    found = running(rig, hung + 62 * MIN, launched, state="stopping")
    assert (found["recovery"], found["notice"]) == ("failed", None)
    assert steps(rig)[-1] is Action.FAILED
    assert published(rig) == 1


def test_a_stop_whose_record_was_lost_is_adopted_once_the_machine_is_stopping(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    hung, launched = hang(rig)
    rig.parameters()
    rig.instance("running", launched)
    rig.ping(LOST, hung + MIN)
    rig.stop_accepted()
    rig.message()
    unwritable(rig, monkeypatch)
    with pytest.raises(StoreUnavailableError):
        rig.tick(hung + 25 * MIN)
    monkeypatch.undo()
    assert steps(rig) == []

    found = running(rig, hung + 28 * MIN, launched, state="stopping")
    assert (found["recovery"], found["notice"], asked(rig)) == ("stop", None, [])
    assert running(rig, hung + 40 * MIN, launched, state="stopping")["recovery"] is None
    found = running(rig, hung + 44 * MIN, launched, state="stopping", stop=True)
    assert found["recovery"] == "force"
    found = running(rig, hung + 60 * MIN, launched, state="stopping", message=True)
    assert (found["recovery"], found["notice"]) == ("failed", "raise no_heartbeat")
    assert stops(rig) == [False, True]
    assert published(rig) == 2


def test_a_stop_whose_record_was_lost_is_asked_again_without_a_second_notice(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    hung, launched = hang(rig)
    rig.parameters()
    rig.instance("running", launched)
    rig.ping(LOST, hung + MIN)
    rig.stop_accepted()
    rig.message()
    unwritable(rig, monkeypatch)
    with pytest.raises(StoreUnavailableError):
        rig.tick(hung + 25 * MIN)
    monkeypatch.undo()

    lost = (LOST, hung + MIN)
    found = running(rig, hung + 30 * MIN, launched, ping=lost, stop=False)
    assert (found["recovery"], found["notice"]) == ("stop", None)
    assert stops(rig) == [False, False]
    assert published(rig) == 1
    assert steps(rig) == [Action.STOP]
    assert running(rig, hung + 35 * MIN, launched, state="stopping")["recovery"] is None


def test_a_record_that_changed_while_it_was_written_is_read_and_written_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    hung, launched = hang(rig)
    real = rig.store.recoveries.add
    tries: list[Recovery] = []

    def raced(entry: Recovery) -> object:
        tries.append(entry)
        if len(tries) == 1:
            raise LifecycleRaceError("the record changed")
        return real(entry)

    monkeypatch.setattr(rig.store.recoveries, "add", raced)
    found = running(
        rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True
    )
    assert found["problems"] == []
    assert len(tries) == 2
    assert steps(rig) == [Action.STOP]


@pytest.mark.parametrize("quiet", ["a sleep after the last beat", "a stopped beat"])
def test_a_stopping_machine_that_is_powering_itself_off_is_not_adopted(
    rig: Rig, quiet: str
) -> None:
    now = rig.now
    launched = now - timedelta(hours=3)
    if quiet.startswith("a sleep"):
        boot(rig, launched, (now - timedelta(hours=1),))
        sleep_record(rig, now - timedelta(minutes=50))
    else:
        boot(rig, launched, (now - timedelta(hours=1),), step=None, stopped=Stopped.IDLE)
    found = running(rig, now, launched, state="stopping")
    assert found["recovery"] is None
    assert steps(rig) == []


def test_a_tick_with_little_time_left_asks_aws_nothing_and_still_alerts(rig: Rig) -> None:
    hung, launched = hang(rig)
    rig.submit()
    with request_budget(12.0):
        found = running(rig, hung + 25 * MIN, launched, message=True)
    assert found["notice"] == "raise no_heartbeat"
    assert found["recovery"] is None
    assert asked(rig) == []
    assert steps(rig) == []


def test_the_fifty_first_step_is_stored_and_the_oldest_dropped(rig: Rig) -> None:
    first = rig.now
    for i in range(51):
        at = first + i * MIN
        add(rig, at - MIN, at, Action.FORCE)
    found = rig.store.recoveries.read()
    assert found is not None
    assert len(found.entries) == 50
    assert found.entries[0].at == first + MIN
    assert found.entries[-1].at == first + 50 * MIN


def damage(rig: Rig) -> None:
    rig.store.records.client.put_item(  # type: ignore[attr-defined]
        TableName=rig.store.records.table_name,  # type: ignore[attr-defined]
        Item={"pk": s("LIFECYCLE"), "sk": s("RECOVERY"), "record": s("{"), "version": n(0)},
    )


def test_a_damaged_steps_record_does_not_keep_a_stopped_machine_from_starting(rig: Rig) -> None:
    hung, launched = hang(rig)
    rig.submit()
    damage(rig)
    rig.parameters()
    rig.instance("stopped", launched)
    rig.start_accepted()
    found = rig.tick(hung + 30 * MIN)
    assert (found["started"], found["reason"]) == (True, "work")
    assert "StartInstances" in rig.operations


def test_a_damaged_steps_record_does_not_keep_the_alert_from_going_out(rig: Rig) -> None:
    hung, launched = hang(rig)
    rig.submit()
    damage(rig)
    rig.parameters()
    rig.instance("running", launched)
    rig.message()
    with pytest.raises(DamagedRecoveriesError):
        rig.tick(hung + 25 * MIN)
    assert len(rig.messages()) == 1
    assert "not beating" in rig.messages()[0]
    assert stops(rig) == []


def first_stop_not_told(rig: Rig, hung: datetime, launched: datetime) -> None:
    rig.parameters()
    rig.instance("running", launched)
    rig.ping(LOST, hung + MIN)
    rig.stop_accepted()
    rig.message_failed()
    with pytest.raises(ClientError):
        rig.tick(hung + 25 * MIN)


def test_a_stopped_notice_that_did_not_go_out_is_sent_by_a_later_tick(rig: Rig) -> None:
    hung, launched = hang(rig)
    first_stop_not_told(rig, hung, launched)
    assert steps(rig) == [Action.STOP]
    assert owing(rig) == [Owed(launched_at=launched, at=hung + 25 * MIN, tries=0)]
    assert stops(rig) == [False]

    found = running(rig, hung + 28 * MIN, launched, state="stopping", message=True)
    assert (found["recovery"], found["notice"]) == (None, "raise no_heartbeat")
    assert f"stopped the machine at {hung + 25 * MIN:%Y-%m-%d %H:%M} UTC" in rig.messages()[0]
    held = rig.alert()
    assert held is not None
    assert held.key.endswith(":stopped")
    assert owing(rig) == []

    assert running(rig, hung + 31 * MIN, launched, state="stopping")["notice"] is None
    assert published(rig) == 2
    assert stops(rig) == [False]


def test_a_stopped_notice_is_sent_once_when_the_first_one_went_out(rig: Rig) -> None:
    hung, launched = hang(rig)
    running(rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True)
    assert steps(rig) == [Action.STOP]
    assert owing(rig) == []
    for minutes in (28, 31, 34):
        assert running(rig, hung + minutes * MIN, launched, state="stopping")["notice"] is None
    assert published(rig) == 1


def test_a_lost_stopped_notice_is_sent_once_after_the_machine_has_stopped(rig: Rig) -> None:
    hung, launched = hang(rig)
    first_stop_not_told(rig, hung, launched)

    found = running(rig, hung + 30 * MIN, launched, state="stopped", message=True)
    assert found["notice"] == "raise no_heartbeat"
    assert len(rig.messages()) == 1
    assert "stopped the machine at" in rig.messages()[0]
    assert owing(rig) == []
    running(rig, hung + 35 * MIN, launched, state="stopped")
    assert rig.messages() == []
    assert published(rig) == 2


def test_a_lost_stopped_notice_survives_the_machine_starting_again(rig: Rig) -> None:
    hung, launched = hang(rig)
    rig.submit()
    first_stop_not_told(rig, hung, launched)

    rig.parameters()
    rig.instance("stopped", launched)
    rig.start_accepted()
    found = rig.tick(hung + 30 * MIN)
    assert found["started"] is True
    assert rig.messages() == []
    assert [e.tries for e in owing(rig)] == [0]

    restarted = hung + 31 * MIN
    boot(rig, restarted, (restarted + 3 * MIN,))
    found = running(rig, restarted + 5 * MIN, restarted, message=True)
    assert found["notice"] == "raise no_heartbeat"
    assert "stopped the machine at" in rig.messages()[0]
    assert owing(rig) == []


def test_a_stopped_notice_that_keeps_failing_is_tried_a_fixed_number_of_times(rig: Rig) -> None:
    hung, launched = hang(rig)
    add(rig, launched, hung + 25 * MIN)
    owe(rig, launched, hung + 25 * MIN)
    for minutes in (27, 29, 31, 33):
        rig.parameters()
        rig.instance("stopping", launched)
        rig.message_failed()
        with pytest.raises(ClientError):
            rig.tick(hung + minutes * MIN)
    assert [e.tries for e in owing(rig)] == [MAX_RESENDS]
    found = running(rig, hung + 35 * MIN, launched, state="stopping")
    assert found["notice"] is None
    assert published(rig) == MAX_RESENDS


def test_a_stopped_notice_is_dropped_an_hour_after_the_stop(rig: Rig) -> None:
    hung, launched = hang(rig)
    add(rig, launched, hung + 25 * MIN)
    owe(rig, launched, hung + 25 * MIN)
    found = running(rig, hung + 86 * MIN, launched, state="stopped")
    assert found["problems"] == []
    assert published(rig) == 0


def test_a_sent_notice_whose_record_cannot_be_forgotten_is_not_sent_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    hung, launched = hang(rig)
    add(rig, launched, hung + 25 * MIN)
    owe(rig, launched, hung + 25 * MIN)
    real = rig.store.owed.change
    calls: list[int] = []

    def flaky(now: datetime, edit: Callable[[tuple[Owed, ...]], tuple[Owed, ...]]) -> object:
        calls.append(1)
        if len(calls) == 2:
            raise StoreUnavailableError("the write was not confirmed")
        return real(now, edit)

    monkeypatch.setattr(rig.store.owed, "change", flaky)
    running(rig, hung + 27 * MIN, launched, state="stopping", message=True)
    assert [e.tries for e in owing(rig)] == [1]
    found = running(rig, hung + 29 * MIN, launched, state="stopping")
    assert found["notice"] is None
    assert owing(rig) == []
    assert published(rig) == 1


def test_a_notice_that_cannot_be_counted_is_not_sent(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    hung, launched = hang(rig)
    add(rig, launched, hung + 25 * MIN)
    owe(rig, launched, hung + 25 * MIN)

    def refuse(now: datetime, edit: object) -> object:
        raise StoreUnavailableError("the write was not confirmed")

    monkeypatch.setattr(rig.store.owed, "change", refuse)
    found = running(rig, hung + 28 * MIN, launched, state="stopping")
    assert found["notice"] == "raise no_heartbeat"
    assert found["problems"] == []
    assert published(rig) == 0


def test_a_stop_stored_before_owed_notices_existed_owes_nothing(rig: Rig) -> None:
    hung, launched = hang(rig)
    add(rig, launched, hung + 25 * MIN)
    assert rig.store.owed.read() is None
    found = running(rig, hung + 28 * MIN, launched, state="stopping")
    assert (found["notice"], found["recovery"], found["problems"]) == (None, None, [])
    assert running(rig, hung + 31 * MIN, launched, state="stopped")["problems"] == []
    assert published(rig) == 0


def damage_owed(rig: Rig) -> None:
    rig.store.records.client.put_item(  # type: ignore[attr-defined]
        TableName=rig.store.records.table_name,  # type: ignore[attr-defined]
        Item={"pk": s("LIFECYCLE"), "sk": s("OWED"), "record": s("{"), "version": n(0)},
    )


def test_a_damaged_owed_record_fails_no_tick_and_is_replaced_by_the_next_stop(rig: Rig) -> None:
    hung, launched = hang(rig)
    damage_owed(rig)
    found = running(rig, hung + 10 * MIN, launched)
    assert found["problems"] == []
    first_stop_not_told(rig, hung, launched)
    assert owing(rig) == [Owed(launched_at=launched, at=hung + 25 * MIN, tries=0)]


def test_the_recovery_item_keeps_only_what_the_function_before_it_loads(rig: Rig) -> None:
    hung, launched = hang(rig)
    first_stop_not_told(rig, hung, launched)
    running(rig, hung + 28 * MIN, launched, state="stopping", message=True)
    running(rig, hung + 41 * MIN, launched, state="stopping", stop=True)
    running(rig, hung + 57 * MIN, launched, state="stopping", message=True)
    text = stored(rig, "RECOVERY")
    assert text is not None
    body = json.loads(text)
    assert set(body) == {"schema_version", "version", "entries"}
    assert [e["action"] for e in body["entries"]] == ["stop", "force", "failed"]
    for entry in body["entries"]:
        assert set(entry) == {"launched_at", "at", "action"}
    owed_text = stored(rig, "OWED")
    assert owed_text is not None
    assert "owed" not in text
