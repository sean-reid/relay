from collections.abc import Callable
from pathlib import Path

import pytest
from control_fixture import (
    CANCELLED,
    PAUSED,
    PHONE,
    RUNNING,
    at,
    go,
)

from bundle_fixture import Bundle
from records_fixture import OWNER, T0, submit_run
from relay_domain.control import NEVER_PAUSED, RunControl, StoreControl, Wanted, pending
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState, TaskState
from relay_domain.summary import RunSummary
from relay_store.backend import Backend, file_backend
from relay_store.control import ControlRecords
from relay_store.dynamo import DynamoRecords
from relay_store.errors import (
    CancellingError,
    ControlTimeError,
    NotLiveError,
    NotPausedError,
    UnknownRunError,
)
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl
from relay_store.records import Records

UNKNOWN_RUN = "0194f5a0-0000-7000-8000-000000000009"


def test_a_run_nobody_asked_anything_of_has_no_control(
    control: ControlRecords, run_id: str
) -> None:
    assert control.control(run_id) is None


def test_a_pause_is_stored_at_version_zero_and_read_back_equal(
    control: ControlRecords, run_id: str
) -> None:
    decided = control.request(run_id, PAUSED, PHONE, at(1))
    assert decided.changed
    assert decided.control == RunControl(
        schema_version="1.0",
        run_id=run_id,
        wanted=PAUSED,
        requested_by=PHONE,
        requested_at=at(1),
        version=0,
    )
    assert control.control(run_id) == decided.control


def test_asking_again_for_what_is_wanted_changes_nothing_and_keeps_the_version(
    control: ControlRecords, run_id: str
) -> None:
    first = control.request(run_id, PAUSED, PHONE, at(1))
    again = control.request(run_id, PAUSED, OWNER, at(2))
    assert (again.changed, again.control) == (False, first.control)
    assert control.control(run_id) == first.control


def test_each_change_counts_one_version(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    assert control.request(run_id, PAUSED, PHONE, at(1)).control.version == 0
    go(records, run_id, RunState.PAUSED)
    assert control.request(run_id, RUNNING, PHONE, at(2)).control.version == 1
    assert control.request(run_id, CANCELLED, PHONE, at(3)).control.version == 2


def test_a_pause_is_pending_until_the_controller_moves_the_run(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    go(records, run_id, RunState.RUNNING)
    held = control.request(run_id, PAUSED, PHONE, at(2)).control
    assert pending(held, records.run(run_id).state)
    go(records, run_id, RunState.PAUSED, 3)
    assert not pending(control.control(run_id), records.run(run_id).state)
    assert control.request(run_id, PAUSED, PHONE, at(4)).changed is False


def test_a_resume_withdraws_a_pause_that_was_not_yet_applied(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    go(records, run_id, RunState.RUNNING)
    control.request(run_id, PAUSED, PHONE, at(2))
    withdrawn = control.request(run_id, RUNNING, PHONE, at(3))
    assert withdrawn.changed
    assert (withdrawn.control.wanted, withdrawn.control.version) == (RUNNING, 1)
    assert not pending(withdrawn.control, records.run(run_id).state)


def test_a_resume_of_a_paused_run_is_pending_and_a_repeat_is_unchanged(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    control.request(run_id, PAUSED, PHONE, at(1))
    go(records, run_id, RunState.PAUSED)
    resumed = control.request(run_id, RUNNING, PHONE, at(2))
    assert resumed.changed
    assert pending(resumed.control, RunState.PAUSED)
    repeat = control.request(run_id, RUNNING, OWNER, at(3))
    assert (repeat.changed, repeat.control) == (False, resumed.control)


def test_a_resume_of_a_run_that_is_not_paused_is_refused_and_writes_nothing(
    control: ControlRecords, run_id: str
) -> None:
    with pytest.raises(NotPausedError):
        control.request(run_id, RUNNING, PHONE, at(1))
    assert control.control(run_id) is None


def test_a_resume_after_the_run_was_resumed_is_refused(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    control.request(run_id, PAUSED, PHONE, at(1))
    go(records, run_id, RunState.PAUSED)
    control.request(run_id, RUNNING, PHONE, at(2))
    go(records, run_id, RunState.QUEUED, 3)
    with pytest.raises(NotPausedError):
        control.request(run_id, RUNNING, PHONE, at(4))


def test_a_run_waiting_on_the_owner_can_be_asked_to_pause(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    go(records, run_id, RunState.RUNNING)
    go(records, run_id, RunState.NEEDS_INPUT, 2)
    assert control.request(run_id, PAUSED, PHONE, at(3)).changed


def test_a_pause_of_a_paused_run_nobody_asked_about_is_recorded(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    go(records, run_id, RunState.PAUSED)
    decided = control.request(run_id, PAUSED, PHONE, at(2))
    assert decided.changed
    assert control.control(run_id) == decided.control


def test_a_cancel_blocks_a_pause_and_a_resume_and_a_repeat_is_unchanged(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    cancelled = control.request(run_id, CANCELLED, PHONE, at(1))
    for wanted in (PAUSED, RUNNING):
        with pytest.raises(CancellingError):
            control.request(run_id, wanted, PHONE, at(2))
    repeat = control.request(run_id, CANCELLED, OWNER, at(3))
    assert (repeat.changed, repeat.control) == (False, cancelled.control)
    assert control.control(run_id) == cancelled.control


def test_a_cancel_replaces_a_pause_or_a_resume(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    control.request(run_id, PAUSED, PHONE, at(1))
    cancelled = control.request(run_id, CANCELLED, PHONE, at(2))
    assert (cancelled.changed, cancelled.control.version) == (True, 1)


def test_nothing_is_asked_of_an_ended_run_but_a_repeated_cancel(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    control.request(run_id, CANCELLED, PHONE, at(1))
    go(records, run_id, RunState.CANCELLED)
    for wanted in (PAUSED, RUNNING):
        with pytest.raises(NotLiveError):
            control.request(run_id, wanted, PHONE, at(2))
    assert control.request(run_id, CANCELLED, PHONE, at(3)).changed is False
    assert not pending(control.control(run_id), RunState.CANCELLED)


@pytest.mark.parametrize("ending", [RunState.FAILED, RunState.INCOMPLETE])
def test_a_run_that_ended_on_its_own_takes_no_request_even_a_second_cancel(
    records: Records, control: ControlRecords, bundle: Bundle, ending: RunState
) -> None:
    run = submit_run(records, bundle, key="ended")
    go(records, run, RunState.RUNNING)
    control.request(run, CANCELLED, PHONE, at(1))
    go(records, run, ending, 2)
    for wanted in Wanted:
        with pytest.raises(NotLiveError):
            control.request(run, wanted, PHONE, at(3))


def test_a_run_that_ended_without_a_control_takes_no_request(
    records: Records, control: ControlRecords, bundle: Bundle
) -> None:
    run = submit_run(records, bundle, key="ended")
    go(records, run, RunState.RUNNING)
    go(records, run, RunState.FAILED, 2)
    for wanted in Wanted:
        with pytest.raises(NotLiveError):
            control.request(run, wanted, PHONE, at(3))
    assert control.control(run) is None


@pytest.mark.parametrize(
    "call",
    [
        lambda control: control.control(UNKNOWN_RUN),
        lambda control: control.request(UNKNOWN_RUN, PAUSED, PHONE, T0),
    ],
)
def test_a_run_the_store_does_not_have_is_refused(
    control: ControlRecords, call: Callable[[ControlRecords], object]
) -> None:
    with pytest.raises(UnknownRunError):
        call(control)


def test_two_runs_do_not_see_each_others_controls(
    records: Records, control: ControlRecords, bundle: Bundle, run_id: str
) -> None:
    other = submit_run(records, bundle, key="key-2")
    mine = control.request(run_id, PAUSED, PHONE, at(1))
    assert control.control(other) is None
    assert control.request(other, CANCELLED, PHONE, at(2)).control.version == 0
    assert control.control(run_id) == mine.control
    assert control.control(other) is not None


def test_a_store_never_paused_reads_as_the_default_and_writes_nothing(
    records: Records, control: ControlRecords
) -> None:
    assert control.store_control() == NEVER_PAUSED
    assert (NEVER_PAUSED.version, NEVER_PAUSED.spans, NEVER_PAUSED.paused) == (0, (), False)
    unchanged = control.set_store(False, PHONE, at(1))
    assert (unchanged.changed, unchanged.control) == (False, NEVER_PAUSED)
    if isinstance(records, LocalStore):
        assert not (records.root / "control.json").exists()
    else:
        assert isinstance(records, DynamoRecords)
        assert records._get("STORE", "CONTROL", 1e12) is None


def test_the_store_switch_opens_and_closes_one_span_per_pause(control: ControlRecords) -> None:
    first = control.set_store(True, PHONE, at(10))
    assert first.changed
    assert (first.control.paused, first.control.version) == (True, 1)
    assert first.control.spans == ((at(10), None),)
    assert control.store_control() == first.control

    repeat = control.set_store(True, OWNER, at(11))
    assert (repeat.changed, repeat.control) == (False, first.control)

    resumed = control.set_store(False, OWNER, at(30))
    assert (resumed.control.paused, resumed.control.version) == (False, 2)
    assert resumed.control.spans == ((at(10), at(30)),)
    assert (resumed.control.changed_by, resumed.control.changed_at) == (OWNER, at(30))
    assert control.set_store(False, PHONE, at(31)).changed is False

    for index, minute in enumerate((40, 60, 90)):
        control.set_store(True, PHONE, at(minute))
        control.set_store(False, PHONE, at(minute + 5))
        assert len(control.store_control().spans) == index + 2
    final = control.store_control()
    assert final.version == 8
    assert final.spans == (
        (at(10), at(30)),
        (at(40), at(45)),
        (at(60), at(65)),
        (at(90), at(95)),
    )


def test_an_owners_pause_takes_over_a_controllers_and_a_controller_never_takes_over_back(
    control: ControlRecords,
) -> None:
    month = Actor(kind=ActorKind.CONTROLLER, id="month-limit")
    control.set_store(True, month, at(10))
    assert control.set_store(True, month, at(11)).changed is False
    taken = control.set_store(True, PHONE, at(12))
    assert taken.changed
    stored = control.store_control()
    assert (stored.changed_by, stored.changed_at, stored.version) == (PHONE, at(12), 2)
    assert stored.spans == ((at(10), None),)
    assert control.set_store(True, month, at(13)).changed is False
    assert control.set_store(True, PHONE, at(14)).changed is False
    assert control.store_control() == stored


def test_a_store_change_dated_before_the_span_it_touches_is_refused_and_writes_nothing(
    control: ControlRecords,
) -> None:
    control.set_store(True, PHONE, at(10))
    with pytest.raises(ControlTimeError):
        control.set_store(False, PHONE, at(9))
    assert control.store_control().spans == ((at(10), None),)
    control.set_store(False, PHONE, at(20))
    with pytest.raises(ControlTimeError):
        control.set_store(True, PHONE, at(19))
    assert control.store_control().spans == ((at(10), at(20)),)
    assert control.store_control().version == 2


def test_the_store_switch_leaves_a_runs_own_control_alone(
    control: ControlRecords, run_id: str
) -> None:
    mine = control.request(run_id, PAUSED, PHONE, at(1))
    control.set_store(True, PHONE, at(2))
    control.set_store(False, PHONE, at(3))
    assert control.control(run_id) == mine.control


def test_saving_controls_changes_nothing_else_about_the_run(
    records: Records, control: ControlRecords, run_id: str
) -> None:
    summary = RunSummary(
        schema_version="1.0",
        run_id=run_id,
        tasks=dict.fromkeys(TaskState, 0),
        attempts=0,
        settled_usd="0.00",
        updated_at=T0,
    )
    records.save_summary(summary)
    before = (records.run(run_id), records.events(run_id), records.summaries([run_id]))
    listing = records.runs()

    control.request(run_id, PAUSED, PHONE, at(1))
    control.request(run_id, CANCELLED, PHONE, at(2))
    control.set_store(True, PHONE, at(3))

    assert (records.run(run_id), records.events(run_id), records.summaries([run_id])) == before
    assert records.runs() == listing
    assert records.tasks(run_id) == ()
    assert records.questions(run_id) == ()


def test_a_run_control_does_not_look_like_a_pending_move_to_recovery(
    tmp_path: Path, bundle: Bundle
) -> None:
    store = LocalStore(tmp_path / "store")
    run = submit_run(store, bundle)
    wished = LocalControl(store).request(run, PAUSED, PHONE, at(1))
    store.scratch.recover(run)
    LocalControl(store).set_store(True, PHONE, at(2))
    store.scratch.recover(run)
    assert LocalControl(store).control(run) == wished.control
    assert store.run(run).state is RunState.QUEUED
    assert len(store.events(run)) == 1
    assert sorted(path.name for path in (store.root / "runs" / run).rglob("pending.json")) == []


def test_the_file_store_keeps_each_control_in_its_own_file(tmp_path: Path, bundle: Bundle) -> None:
    store = LocalStore(tmp_path / "store")
    run = submit_run(store, bundle)
    LocalControl(store).request(run, PAUSED, PHONE, at(1))
    LocalControl(store).set_store(True, PHONE, at(2))
    assert RunControl.model_validate_json((store.root / "runs" / run / "control.json").read_text())
    assert StoreControl.model_validate_json((store.root / "control.json").read_text()).paused


def test_the_backend_carries_the_control_beside_the_records(tmp_path: Path, bundle: Bundle) -> None:
    backend = file_backend(tmp_path / "store")
    run = submit_run(backend.records, bundle)
    saved = backend.control.request(run, PAUSED, PHONE, at(1))
    assert file_backend(tmp_path / "store").control.control(run) == saved.control


def test_the_cloud_backend_carries_the_control_beside_the_records(
    cloud: Backend, bundle: Bundle
) -> None:
    run = submit_run(cloud.records, bundle)
    saved = cloud.control.request(run, PAUSED, PHONE, at(1))
    switched = cloud.control.set_store(True, PHONE, at(2))
    assert cloud.control.control(run) == saved.control
    assert cloud.control.store_control() == switched.control


def test_a_release_conditional_on_a_version_that_moved_changes_nothing(
    control: ControlRecords,
) -> None:
    month = Actor(kind=ActorKind.CONTROLLER, id="month-limit")
    paused = control.set_store(True, month, at(1))
    control.set_store(True, OWNER, at(2))
    kept = control.set_store(False, month, at(3), if_version=paused.control.version)
    assert not kept.changed
    assert control.store_control().paused
    released = control.set_store(False, OWNER, at(4), if_version=control.store_control().version)
    assert released.changed
    assert not control.store_control().paused
