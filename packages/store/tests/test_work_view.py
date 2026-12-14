"""The views of the store alone, from hand-built records, on each store."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest
import yaml
from control_fixture import PAUSED, damage_run_control, damage_store_control, go

from bundle_fixture import Bundle
from records_fixture import OWNER, T0, damage, damage_run, make_task, move
from relay_domain.choice import Asked, RunView
from relay_domain.control import Wanted
from relay_domain.loading import load_yaml
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.states import RunState, TaskState
from relay_domain.work import MONTH_ACTOR, Due, Month, Why, month_end
from relay_store.control import ControlRecords
from relay_store.dynamo import DynamoRecords
from relay_store.errors import StoreError, StoreUnavailableError
from relay_store.inputs import Inputs
from relay_store.local import LocalStore
from relay_store.reading import workability
from relay_store.records import Records
from relay_store.work_view import store_views

NOW = T0 + timedelta(days=1)

PLAIN: dict[str, Any] = {
    "workable": False,
    "asked": Asked.NO,
    "automatic": False,
    "reached_publishing": None,
    "publish_not_before": None,
    "wanted": None,
    "control_pending": False,
    "control_damaged": False,
    "store_paused": False,
    "stop_due": False,
    "default_at": None,
}


def minutes(count: int) -> datetime:
    return T0 + timedelta(minutes=count)


@dataclass
class Rig:
    records: Records
    control: ControlRecords
    inputs: Inputs
    run_id: str

    def run_to(self, *states: RunState) -> None:
        for number, state in enumerate(states, 1):
            go(self.records, self.run_id, state, number)

    def views(self, now: datetime = NOW) -> list[RunView]:
        found = store_views(self.records, self.inputs, self.control, now)
        assert found.complete
        return found.runs()

    def block_a_task(self) -> str:
        task = make_task(self.records, self.run_id)
        ready = move(self.records, task, TaskState.READY)
        move(self.records, ready, TaskState.BLOCKED, 2)
        return task.task_id

    def ask(self, task_id: str, kind: QuestionKind = QuestionKind.OTHER, wait: bool = False) -> Any:
        question = raised(
            AskedQuestion(
                kind=kind,
                text="Which one?",
                choices=("A", "B"),
                default_choice="A" if wait else None,
            ),
            run_id=self.run_id,
            task_id=task_id,
            attempt_id=f"{task_id}-1",
            number=1,
            position=1,
            asked_by=Asker.WORKER,
            at=minutes(3),
            default_after=timedelta(hours=8) if wait else None,
        )
        self.records.ask([question])
        return question


@pytest.fixture
def inputs(records: Records, request: pytest.FixtureRequest) -> Inputs:
    if isinstance(records, LocalStore):
        return records
    assert isinstance(records, DynamoRecords)
    found: Inputs = request.getfixturevalue("s3")
    return found


def rig(
    records: Records,
    control: ControlRecords,
    inputs: Inputs,
    edit: Callable[[dict[str, Any]], None] | None = None,
    key: str = "key-1",
) -> Rig:
    bundle = Bundle()
    if edit is not None:
        manifest = load_yaml(bundle.files["run.yaml"].decode())
        edit(manifest)
        bundle.files["run.yaml"] = yaml.safe_dump(manifest).encode()
    content = bundle.store_in(inputs)
    run = records.submit(inputs.index(content), inputs.manifest(content), key, OWNER, T0).run
    return Rig(records, control, inputs, run.run_id)


def on_request(manifest: dict[str, Any]) -> None:
    manifest["policy"]["publication"] = "on_request"


def two_hours(manifest: dict[str, Any]) -> None:
    manifest["execution"]["deadline_hours"] = 2


@pytest.fixture
def one(records: Records, control: ControlRecords, inputs: Inputs) -> Rig:
    return rig(records, control, inputs)


def test_a_queued_run_has_a_plain_view(one: Rig) -> None:
    assert one.views() == [RunView.from_store(RunState.QUEUED, **PLAIN)]


def test_a_view_carries_the_version_it_was_read_at(one: Rig) -> None:
    one.run_to(RunState.RUNNING)
    found = store_views(one.records, one.inputs, one.control, NOW)
    (stored,) = found.views
    assert (stored.run_id, stored.version) == (one.run_id, one.records.run(one.run_id).version)
    assert found.month == Month()


def test_a_run_that_ended_has_no_view(one: Rig) -> None:
    one.run_to(RunState.RUNNING, RunState.INCOMPLETE)
    assert one.views() == []


def test_a_run_the_owner_asked_to_pause_is_pending_a_pause(one: Rig) -> None:
    one.control.request(one.run_id, PAUSED, OWNER, minutes(1))
    (view,) = one.views()
    assert (view.wanted, view.control_pending) == (Wanted.PAUSED, True)


def test_a_paused_run_is_read_as_paused(one: Rig) -> None:
    one.run_to(RunState.PAUSED)
    assert one.views() == [RunView.from_store(RunState.PAUSED, **PLAIN)]


def test_a_store_the_owner_paused_holds_every_run(one: Rig) -> None:
    one.control.set_store(True, OWNER, minutes(1))
    found = store_views(one.records, one.inputs, one.control, NOW)
    assert found.runs() == [RunView.from_store(RunState.QUEUED, **{**PLAIN, "store_paused": True})]
    assert found.month == Month()


def test_a_store_held_by_the_month_limit_holds_carries_until_the_months_end(one: Rig) -> None:
    one.control.set_store(True, MONTH_ACTOR, minutes(1))
    found = store_views(one.records, one.inputs, one.control, NOW)
    assert found.runs() == [RunView.from_store(RunState.QUEUED, **PLAIN)]
    assert found.month == Month(True, month_end(NOW))


def test_a_month_hold_from_an_earlier_month_holds_nothing(one: Rig) -> None:
    one.control.set_store(True, MONTH_ACTOR, minutes(1))
    later = T0 + timedelta(days=40)
    found = store_views(one.records, one.inputs, one.control, later)
    assert found.month == Month(True, month_end(T0))
    assert not found.month.holding(later)
    assert found.due(T0, later).now
    soon = store_views(one.records, one.inputs, one.control, NOW)
    assert soon.month.holding(NOW)
    assert not soon.due(T0, NOW).now


def test_a_month_hold_ends_at_the_turn_of_the_month(one: Rig) -> None:
    one.control.set_store(True, MONTH_ACTOR, minutes(1))
    turn = month_end(T0)
    before = turn - timedelta(seconds=1)
    assert not store_views(one.records, one.inputs, one.control, before).due(T0, before).now
    assert store_views(one.records, one.inputs, one.control, turn).due(T0, turn).now


def test_a_run_past_its_deadline_when_the_month_hold_began_owes_its_stop(
    records: Records, control: ControlRecords, inputs: Inputs
) -> None:
    held = rig(records, control, inputs, two_hours)
    control.set_store(True, MONTH_ACTOR, T0 + timedelta(hours=3))
    (view,) = held.views()
    assert view.stop_due


def test_a_deadline_that_falls_inside_the_month_hold_owes_nothing(
    records: Records, control: ControlRecords, inputs: Inputs
) -> None:
    held = rig(records, control, inputs, two_hours)
    control.set_store(True, MONTH_ACTOR, T0 + timedelta(hours=1))
    (view,) = held.views()
    assert not view.stop_due


def test_the_deadline_is_not_asked_outside_a_month_hold(
    records: Records, control: ControlRecords, inputs: Inputs
) -> None:
    held = rig(records, control, inputs, two_hours)
    (view,) = held.views()
    assert not view.stop_due


def test_a_verifying_run_owes_no_stop_in_a_month_hold(
    records: Records, control: ControlRecords, inputs: Inputs
) -> None:
    held = rig(records, control, inputs, two_hours)
    held.run_to(RunState.RUNNING, RunState.VERIFYING)
    control.set_store(True, MONTH_ACTOR, T0 + timedelta(hours=3))
    (view,) = held.views()
    assert not view.stop_due


def test_a_run_control_that_does_not_load_names_the_run_as_damaged(
    one: Rig, records: Records
) -> None:
    one.control.request(one.run_id, PAUSED, OWNER, minutes(1))
    damage_run_control(records, one.run_id)
    found = store_views(one.records, one.inputs, one.control, NOW)
    assert found.runs() == []
    assert found.damaged == (one.run_id,)
    assert found.damaged_versions == {one.run_id: records.run(one.run_id).version}
    assert found.due(T0, NOW) == Due(True, None, Why.WORK)


def test_a_store_control_that_does_not_load_holds_every_run(one: Rig, records: Records) -> None:
    one.control.set_store(True, OWNER, minutes(1))
    damage_store_control(records)
    found = store_views(one.records, one.inputs, one.control, NOW)
    assert found.runs() == [RunView.from_store(RunState.QUEUED, **{**PLAIN, "store_paused": True})]
    assert found.month == Month()


def test_a_blocked_task_with_a_pending_question_is_not_workable(one: Rig) -> None:
    one.run_to(RunState.RUNNING, RunState.NEEDS_INPUT)
    one.ask(one.block_a_task())
    assert one.views() == [RunView.from_store(RunState.NEEDS_INPUT, **PLAIN)]


def test_a_pending_question_with_a_default_gives_the_view_the_time_it_is_taken(one: Rig) -> None:
    one.run_to(RunState.RUNNING, RunState.NEEDS_INPUT)
    question = one.ask(one.block_a_task(), wait=True)
    assert one.views() == [
        RunView.from_store(RunState.NEEDS_INPUT, **{**PLAIN, "default_at": question.default_at})
    ]
    assert one.records.questions(one.run_id)[0].default_at == minutes(3) + timedelta(hours=8)


def test_a_question_that_cannot_take_a_default_gives_the_view_no_time(one: Rig) -> None:
    one.run_to(RunState.RUNNING, RunState.NEEDS_INPUT)
    one.ask(one.block_a_task(), QuestionKind.SCOPE, wait=True)
    assert one.views() == [RunView.from_store(RunState.NEEDS_INPUT, **PLAIN)]


def test_a_blocked_task_with_an_answered_question_is_workable(one: Rig) -> None:
    one.run_to(RunState.RUNNING, RunState.NEEDS_INPUT)
    question = one.ask(one.block_a_task())
    one.records.answer_question(question, "A", OWNER, minutes(4))
    assert one.views() == [RunView.from_store(RunState.NEEDS_INPUT, **{**PLAIN, "workable": True})]


def test_a_blocked_task_with_no_question_is_work_and_nothing_is_written(one: Rig) -> None:
    one.run_to(RunState.RUNNING, RunState.NEEDS_INPUT)
    one.block_a_task()
    before = len(one.records.events(one.run_id))
    assert one.views() == [RunView.from_store(RunState.NEEDS_INPUT, **{**PLAIN, "workable": True})]
    assert one.records.questions(one.run_id) == ()
    assert len(one.records.events(one.run_id)) == before


def test_a_blocked_task_whose_question_is_damaged_is_not_work(one: Rig, records: Records) -> None:
    one.run_to(RunState.RUNNING, RunState.NEEDS_INPUT)
    damage(records, one.ask(one.block_a_task()))
    assert one.views() == [RunView.from_store(RunState.NEEDS_INPUT, **PLAIN)]


def test_a_run_whose_control_decides_the_view_reads_no_tasks_or_questions(
    one: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    one.run_to(RunState.RUNNING, RunState.NEEDS_INPUT)
    one.block_a_task()
    one.control.request(one.run_id, PAUSED, OWNER, minutes(9))

    def refuse(*_: Any) -> Any:
        raise AssertionError("read")

    for name in ("tasks", "questions", "damaged_questions", "publish_request", "events"):
        monkeypatch.setattr(one.records, name, refuse)
    (view,) = one.views()
    assert (view.wanted, view.control_pending, view.workable) == (Wanted.PAUSED, True, False)


def test_a_paused_store_reads_no_tasks_or_questions(
    one: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    one.run_to(RunState.RUNNING, RunState.NEEDS_INPUT)
    one.control.set_store(True, OWNER, minutes(9))

    def refuse(*_: Any) -> Any:
        raise AssertionError("read")

    for name in ("tasks", "questions", "damaged_questions"):
        monkeypatch.setattr(one.records, name, refuse)
    assert one.views() == [
        RunView.from_store(RunState.NEEDS_INPUT, **{**PLAIN, "store_paused": True})
    ]


def test_workability_of_a_queued_run_reads_nothing(
    one: Rig, records: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: Any) -> Any:
        raise StoreError("damaged listing")

    monkeypatch.setattr(records, "damaged_questions", refuse)
    assert workability(records, records.run(one.run_id)).workable


def test_a_publishing_run_that_publishes_automatically_has_no_request_yet(one: Rig) -> None:
    one.run_to(RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING)
    expected = {**PLAIN, "automatic": True, "reached_publishing": minutes(3)}
    assert one.views() == [RunView.from_store(RunState.PUBLISHING, **expected)]


def test_a_publishing_run_that_waits_for_the_owner_is_not_automatic(
    records: Records, control: ControlRecords, inputs: Inputs
) -> None:
    waiting = rig(records, control, inputs, on_request)
    waiting.run_to(RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING)
    assert waiting.views() == [RunView.from_store(RunState.PUBLISHING, **PLAIN)]


def test_a_pending_publish_request_is_asked_and_not_automatic(one: Rig) -> None:
    one.run_to(RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING)
    one.records.request_publish(one.records.run(one.run_id), OWNER, minutes(4))
    expected = {**PLAIN, "asked": Asked.PENDING}
    assert one.views() == [RunView.from_store(RunState.PUBLISHING, **expected)]


def test_a_failed_publish_request_waits_for_its_first_backoff(one: Rig) -> None:
    one.run_to(RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING)
    asked = one.records.request_publish(one.records.run(one.run_id), OWNER, minutes(4))
    one.records.fail_publish(asked.request, "the remote refused the push", minutes(5))
    expected = {
        **PLAIN,
        "asked": Asked.FAILED,
        "publish_not_before": minutes(5) + timedelta(seconds=30),
    }
    assert one.views() == [RunView.from_store(RunState.PUBLISHING, **expected)]


def test_a_run_record_that_does_not_load_is_named_and_makes_the_answer_work_on_each_store(
    one: Rig, records: Records
) -> None:
    second = rig(records, one.control, one.inputs, key="key-2")
    damage_run(records, second.run_id)
    scratch = records.scratch if isinstance(records, LocalStore) else None
    found = store_views(records, one.inputs, one.control, NOW, scratch)
    assert not found.complete
    assert found.due(T0, NOW) == Due(True, None, Why.WORK)
    assert found.listed
    assert found.damaged == (second.run_id,)
    assert found.damaged_versions == {second.run_id: None}
    assert [stored.run_id for stored in found.views] == [one.run_id]


def test_a_run_record_that_is_missing_its_file_does_not_raise(one: Rig, records: Records) -> None:
    if not isinstance(records, LocalStore):
        pytest.skip("a missing file is the file store's")
    (records._run_directory(one.run_id) / "run.json").unlink()
    found = store_views(records, one.inputs, one.control, NOW)
    assert not found.listed
    assert found.due(T0, NOW).now
    named = store_views(records, one.inputs, one.control, NOW, records.scratch)
    assert named.damaged == (one.run_id,)


def test_a_store_that_cannot_be_reached_raises(
    one: Rig, records: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(*_: Any) -> Any:
        raise StoreUnavailableError("timed out")

    monkeypatch.setattr(records, "runs", unreachable)
    with pytest.raises(StoreUnavailableError):
        store_views(records, one.inputs, one.control, NOW)


def test_one_manifest_read_serves_every_run_of_a_revision(
    records: Records, control: ControlRecords, inputs: Inputs, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = rig(records, control, inputs, two_hours, key="key-1")
    rig(records, control, inputs, two_hours, key="key-2")
    control.set_store(True, MONTH_ACTOR, T0 + timedelta(hours=3))
    reads: list[str] = []
    real = inputs.manifest

    def counted(content: str) -> Any:
        reads.append(content)
        return real(content)

    monkeypatch.setattr(inputs, "manifest", counted)
    assert [view.stop_due for view in first.views()] == [True, True]
    assert len(reads) == 1
