"""A task record keeps the count of base-tree cuts through either store, and a record without a
cut serializes with no `base_cuts` key, so an older reader still loads it."""

import json

from bundle_fixture import Bundle
from records_fixture import CONTROLLER, T0, make_task, submit_run
from relay_domain.states import TaskState
from relay_store.records import Records


def test_a_task_record_round_trips_its_base_cuts_through_either_store(
    records: Records, bundle: Bundle
) -> None:
    run_id = submit_run(records, bundle)
    task = make_task(records, run_id)
    cut = task.model_copy(update={"base_cuts": 2})
    records.advance(cut, TaskState.READY, actor=CONTROLLER, at=T0, rationale="cut")
    (found,) = [t for t in records.tasks(run_id) if t.task_id == task.task_id]
    assert found.base_cuts == 2
    cleared = found.model_copy(update={"base_cuts": 0})
    records.advance(cleared, TaskState.RUNNING, actor=CONTROLLER, at=T0, rationale="again")
    (found,) = [t for t in records.tasks(run_id) if t.task_id == task.task_id]
    assert found.base_cuts == 0


def test_a_record_without_a_cut_serializes_as_before_the_field_existed(
    records: Records, bundle: Bundle
) -> None:
    task = make_task(records, submit_run(records, bundle))
    assert "base_cuts" not in json.loads(task.model_dump_json())
    cut = task.model_copy(update={"base_cuts": 1})
    assert json.loads(cut.model_dump_json())["base_cuts"] == 1
