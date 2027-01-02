"""The live records on each store, and every other reader of a run that holds one."""

from datetime import timedelta

import pytest

from bundle_fixture import Bundle
from records_fixture import OWNER, T0, make_attempt, make_task, move, submit_run
from relay_domain.hints import Hint
from relay_domain.progress import (
    CallKind,
    ChangedPath,
    Diffstat,
    LiveStatus,
    LiveStep,
    ToolCall,
)
from relay_domain.states import AttemptState
from relay_store.dynamo import DynamoRecords
from relay_store.errors import UnknownRunError
from relay_store.local import LocalStore
from relay_store.records import Records

UNKNOWN = "0194f5a0-0000-7000-8000-000000000009"


def make(run_id: str, task: str = "api", step: LiveStep = LiveStep.WORKING) -> LiveStatus:
    return LiveStatus(
        schema_version="1.0",
        run_id=run_id,
        task_id=task,
        attempt=1,
        step=step,
        started_at=T0,
        at=T0 + timedelta(seconds=15),
        requests=2,
        spent_nanos=5,
    )


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


def everything(records: Records, run_id: str) -> tuple[object, ...]:
    return (
        records.run(run_id),
        records.runs(),
        records.events(run_id),
        records.tasks(run_id),
        records.attempts(run_id, "rust-implementation"),
        records.attempts_by_task(run_id, ["rust-implementation"]),
        records.candidate(run_id),
        records.publish_request(run_id),
        records.questions(run_id),
        records.damaged_questions(run_id),
        records.pending_questions(),
        records.hints(run_id),
        records.advice(run_id),
        records.breaker(run_id),
        records.summaries([run_id]),
    )


def test_a_status_replaces_the_one_before_it(records: Records, run_id: str) -> None:
    assert records.live(run_id) == ()
    records.save_live(make(run_id))
    records.save_live(make(run_id, step=LiveStep.FINISHED))
    records.save_live(make(run_id, "guide"))
    assert records.live(run_id) == (make(run_id, step=LiveStep.FINISHED), make(run_id, "guide"))


def test_the_diffstat_and_calls_read_back_and_are_replaced(records: Records, run_id: str) -> None:
    busy = make(run_id).model_copy(
        update={
            "diff": Diffstat(
                files=2,
                added=3,
                removed=1,
                paths=(
                    ChangedPath(path="src/é.py", added=3, removed=1),
                    ChangedPath(path="logo.bin", added=None, removed=None),
                ),
            ),
            "calls": (ToolCall(kind=CallKind.RUN, text="ran npm test"),),
        }
    )
    records.save_live(busy)
    assert records.live(run_id) == (busy,)
    assert records.hints_and_live(run_id) == ((), (busy,))
    records.save_live(make(run_id))
    assert records.live(run_id) == (make(run_id),)


def test_no_other_reader_of_the_run_sees_it(records: Records, run_id: str) -> None:
    make_attempt(records, make_task(records, run_id), 1)
    before = everything(records, run_id)
    records.save_live(make(run_id, "rust-implementation"))
    assert everything(records, run_id) == before


def test_a_record_that_does_not_load_is_left_out(records: Records, run_id: str) -> None:
    records.save_live(make(run_id))
    if isinstance(records, LocalStore):
        (records._run_directory(run_id) / "live" / "guide.json").write_text("{not json")
    else:
        assert isinstance(records, DynamoRecords)
        records.client.put_item(
            TableName=records.table_name,
            Item={
                "pk": {"S": f"RUN#{run_id}"},
                "sk": {"S": "LIVE#guide"},
                "record": {"S": "{not json"},
            },
        )
    assert records.live(run_id) == (make(run_id),)


def test_hints_and_live_records_read_together_are_each_what_they_are_alone(
    records: Records, run_id: str
) -> None:
    hint = Hint(
        schema_version="1.0",
        hint_id="h-000000000001",
        run_id=run_id,
        task_id="api",
        text="look at the lexer",
        given_by=OWNER,
        given_at=T0,
    )
    records.give_hint(hint)
    records.save_live(make(run_id))
    records.save_live(make(run_id, "zz-last"))
    assert records.hints_and_live(run_id) == (
        (hint,),
        (make(run_id), make(run_id, "zz-last")),
    )
    assert records.hints(run_id) == (hint,)


def test_a_run_that_does_not_exist_is_refused(records: Records) -> None:
    with pytest.raises(UnknownRunError):
        records.live(UNKNOWN)


def test_only_records_of_attempts_under_way_are_read_for_a_list(
    records: Records, run_id: str, bundle: Bundle
) -> None:
    quiet = submit_run(records, bundle, "key-2")
    make_attempt(records, make_task(records, run_id, "api"), 1)
    running = make_task(records, run_id, "guide")
    move(records, make_attempt(records, running, 1), AttemptState.RUNNING)
    ended = make_task(records, run_id, "cli")
    attempt = move(records, make_attempt(records, ended, 1), AttemptState.RUNNING)
    move(records, attempt, AttemptState.CRASHED)
    done = make_task(records, run_id, "docs")
    move(records, make_attempt(records, done, 1), AttemptState.RUNNING)
    for task in ("api", "guide"):
        records.save_live(make(run_id, task))
    for task in ("cli", "docs"):
        records.save_live(make(run_id, task, LiveStep.FINISHED))
    records.save_live(make(run_id, "no-attempt"))

    assert records.live_under_way([run_id, quiet]) == {
        run_id: (
            make(run_id, "api"),
            make(run_id, "docs", LiveStep.FINISHED),
            make(run_id, "guide"),
        ),
        quiet: (),
    }
    assert records.live_under_way([]) == {}


def test_a_list_read_of_over_100_records_checks_every_attempt(
    records: Records, run_id: str
) -> None:
    tasks = [f"task-{number:03}" for number in range(101)]
    for task in tasks:
        make_attempt(records, make_task(records, run_id, task), 1)
        records.save_live(make(run_id, task, LiveStep.FINISHED))
    found = records.live_under_way([run_id])[run_id]
    assert [status.task_id for status in found] == tasks
