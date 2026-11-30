from typing import Any

from loop_lock_fixture import TTL, at, holder, record_path

from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_domain.control import NEVER_PAUSED
from relay_store import journal
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_control import DynamoControl
from relay_store.dynamo_loop_lock import DynamoLoopLock
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl
from relay_store.local_loop_lock import LocalLoopLock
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


def test_taking_and_renewing_the_lock_leaves_every_read_of_a_run_as_it_was(
    records: Records, lock: Any, bundle: Bundle
) -> None:
    run_id = submit_run(records, bundle)
    before = snapshot(records, run_id)
    held = lock.take(holder("a"), at(1), TTL)
    lock.renew(held, at(2), TTL)
    assert snapshot(records, run_id) == before


def test_the_stores_pause_switch_is_unaffected_by_the_lock(records: Records, lock: Any) -> None:
    control = (
        LocalControl(records) if isinstance(records, LocalStore) else DynamoControl(records)  # type: ignore[arg-type]
    )
    lock.take(holder("a"), at(1), TTL)
    assert control.store_control() == NEVER_PAUSED


def test_the_file_store_keeps_the_lock_outside_every_runs_directory(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = submit_run(store, bundle)
    LocalLoopLock(store).take(holder("a"), at(1), TTL)
    run_directory = store._run_directory(run_id)
    assert record_path(store).exists()
    assert not [path for path in run_directory.rglob("*") if "loop-lock" in str(path)]
    journal.recover(run_directory)
    assert list(FileEvidence(store.scratch).read_every()) == []
    assert [run.run_id for run in store.runs().runs] == [run_id]


def test_the_table_item_carries_no_index_attribute_and_no_index_lists_it(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    submit_run(dynamo, bundle)
    DynamoLoopLock(dynamo).take(holder("a"), at(1), TTL)
    items = dynamo.client.scan(TableName=dynamo.table_name, ConsistentRead=True)["Items"]
    mine = [item for item in items if item["sk"]["S"] == "LOOP_LOCK"]
    assert [item["pk"]["S"] for item in mine] == ["STORE"]
    assert not [item for item in mine if "gsi1pk" in item or "gsi1sk" in item]
    assert not [item for item in mine if "ttl" in item]
    indexed = dynamo.client.scan(
        TableName=dynamo.table_name, IndexName="gsi1", ConsistentRead=False
    )["Items"]
    assert not [item for item in indexed if item["sk"]["S"] == "LOOP_LOCK"]
