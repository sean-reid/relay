"""The live records on each store, and every other reader of a run that holds one."""

from datetime import timedelta

import pytest

from bundle_fixture import Bundle
from records_fixture import T0, make_attempt, make_task, submit_run
from relay_domain.progress import LiveStatus, LiveStep
from relay_store.dynamo import DynamoRecords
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


def test_a_run_nobody_wrote_about_has_none(records: Records) -> None:
    if isinstance(records, DynamoRecords):
        assert records.live(UNKNOWN) == ()
