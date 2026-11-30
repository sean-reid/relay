from typing import Any

from outbox_fixture import BROKE, KEY, KIND, SENT, at

from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_store import journal
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_outbox import DynamoOutbox
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore
from relay_store.local_outbox import LocalOutbox
from relay_store.outbox import OutboxRecords
from relay_store.records import Records


def snapshot(records: Records, run_id: str) -> tuple[Any, ...]:
    return (
        records.run(run_id),
        records.runs(),
        records.events(run_id),
        records.tasks(run_id),
        records.pending_questions(),
        records.summaries([run_id]),
        records.publish_request(run_id),
    )


def test_recording_deliveries_leaves_every_read_of_a_run_as_it_was(
    records: Records, outbox: OutboxRecords, bundle: Bundle
) -> None:
    run_id = submit_run(records, bundle)
    before = snapshot(records, run_id)
    outbox.set_cutover(at(1))
    outbox.record(KEY, KIND, BROKE, at(2))
    outbox.record(f"question/{run_id}/task-1", "question", SENT, at(3))
    assert snapshot(records, run_id) == before


def test_the_file_store_keeps_deliveries_outside_every_runs_directory(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = submit_run(store, bundle)
    outbox = LocalOutbox(store)
    outbox.set_cutover(at(1))
    outbox.record(f"question/{run_id}/task-1", "question", SENT, at(2))
    run_directory = store._run_directory(run_id)
    assert len(list((store.root / "outbox").glob("*.json"))) == 2
    assert not [path for path in run_directory.rglob("*") if "outbox" in str(path)]
    journal.recover(run_directory)
    assert list(FileEvidence(store.scratch).read_every()) == []
    assert [run.run_id for run in store.runs().runs] == [run_id]
    assert store.run(run_id).run_id == run_id


def test_the_table_items_carry_no_index_attribute_and_no_index_lists_them(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    submit_run(dynamo, bundle)
    outbox = DynamoOutbox(dynamo)
    outbox.set_cutover(at(1))
    outbox.record(KEY, KIND, BROKE, at(2))
    items = dynamo.client.scan(TableName=dynamo.table_name, ConsistentRead=True)["Items"]
    mine = [item for item in items if item["pk"]["S"] == "OUTBOX"]
    assert sorted(item["sk"]["S"] for item in mine) == ["CUTOVER", f"DELIVERY#{KEY}"]
    assert not [item for item in mine if "gsi1pk" in item or "gsi1sk" in item]
    indexed = dynamo.client.scan(
        TableName=dynamo.table_name, IndexName="gsi1", ConsistentRead=False
    )["Items"]
    assert not [item for item in indexed if item["pk"]["S"] == "OUTBOX"]
