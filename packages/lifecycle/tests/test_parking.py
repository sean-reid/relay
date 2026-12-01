"""The newest owner act on a parked run, read from a real store."""

from datetime import datetime, timedelta

from records_fixture import OWNER, T0, make_task, move
from relay_domain.control import Wanted
from relay_domain.events import Actor, ActorKind
from relay_domain.lifecycle import HostUpdate, Parked, Sleep, Why
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.states import TaskState
from relay_domain.work import MONTH_ACTOR
from relay_lifecycle.parking import newest_owner_acts
from relay_store.work_view import store_views
from rig_fixture import Rig

NOW = T0 + timedelta(days=1)


def minutes(count: int) -> datetime:
    return T0 + timedelta(minutes=count)


def acts(rig: Rig, run_id: str) -> dict[str, datetime | None]:
    version = rig.store.records.run(run_id).version
    sleep = Sleep(
        slept_at=NOW - timedelta(hours=1),
        wake_at=None,
        cutover_at=T0,
        parked=(Parked(run_id=run_id, version=version, why=Why.HOLD),),
        release="v1.0.0",
        limit_usd="40.00",
        status=0,
        host_update=HostUpdate.OK,
    )
    store = rig.store
    views = store_views(store.records, store.inputs, store.control, NOW)
    return dict(newest_owner_acts(store.records, store.control, sleep, views, NOW))


def test_a_run_nobody_acted_on_has_no_act(rig: Rig) -> None:
    run_id = rig.submit()
    assert acts(rig, run_id) == {run_id: None}


def test_a_run_not_parked_is_left_out(rig: Rig) -> None:
    run_id = rig.submit()
    other = rig.submit("key-2")
    found = acts(rig, run_id)
    assert other not in found


def test_a_control_request_is_an_act(rig: Rig) -> None:
    run_id = rig.submit()
    asked = NOW - timedelta(minutes=10)
    rig.store.control.request(run_id, Wanted.PAUSED, OWNER, asked)
    assert acts(rig, run_id) == {run_id: asked}


def test_an_answered_question_is_an_act_and_the_newest_wins(rig: Rig) -> None:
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
        at=minutes(3),
    )
    records.ask([question])
    answered = NOW - timedelta(minutes=20)
    records.answer_question(question, "A", OWNER, answered)
    assert acts(rig, run_id) == {run_id: answered}
    later = NOW - timedelta(minutes=5)
    rig.store.control.request(run_id, Wanted.PAUSED, OWNER, later)
    assert acts(rig, run_id) == {run_id: later}


def test_an_owner_change_of_the_whole_store_is_an_act_on_every_run(rig: Rig) -> None:
    run_id = rig.submit()
    changed = NOW - timedelta(minutes=30)
    rig.store.control.set_store(True, Actor(kind=ActorKind.OWNER, id="phone"), changed)
    assert acts(rig, run_id) == {run_id: changed}


def test_the_month_limit_pausing_the_store_is_not_an_act(rig: Rig) -> None:
    run_id = rig.submit()
    rig.store.control.set_store(True, MONTH_ACTOR, NOW - timedelta(minutes=30))
    assert acts(rig, run_id) == {run_id: None}
