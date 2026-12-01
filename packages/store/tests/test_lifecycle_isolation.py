from typing import Any

from lifecycle_fixture import alert_of, at, beat_of, record_path, sleep_of
from loop_lock_fixture import TTL, holder, snapshot

from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_domain.control import NEVER_PAUSED
from relay_store import journal
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_control import DynamoControl
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.evidence import FileEvidence
from relay_store.lifecycle import LifecycleRecords
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl
from relay_store.local_lifecycle import LocalLifecycle
from relay_store.loop_lock import LoopLock
from relay_store.records import Records


def write_everything(lifecycle: LifecycleRecords) -> None:
    lifecycle.sleep(sleep_of(1), at(1))
    lifecycle.beat(beat_of(2))
    lifecycle.alerted(alert_of(3))
    lifecycle.quiet(at(4))
    lifecycle.woke(at(5))


def test_writing_the_record_leaves_every_read_of_a_run_as_it_was(
    records: Records, lifecycle: LifecycleRecords, bundle: Bundle
) -> None:
    run_id = submit_run(records, bundle)
    before = snapshot(records, run_id)
    write_everything(lifecycle)
    assert snapshot(records, run_id) == before


def test_the_stores_pause_switch_is_unaffected_by_the_record(
    records: Records, lifecycle: LifecycleRecords
) -> None:
    control = (
        LocalControl(records) if isinstance(records, LocalStore) else DynamoControl(records)  # type: ignore[arg-type]
    )
    write_everything(lifecycle)
    assert control.store_control() == NEVER_PAUSED


def test_the_record_and_the_loop_lock_do_not_disturb_each_other(
    lifecycle: LifecycleRecords, lock: LoopLock
) -> None:
    slept = lifecycle.sleep(sleep_of(1), at(1))
    held = lock.take(holder("a"), at(2), TTL)
    beaten = lifecycle.beat(beat_of(3))
    renewed = lock.renew(held, at(4), TTL)
    assert (beaten.version, renewed.version) == (1, 1)
    assert lifecycle.read() == beaten
    assert beaten.sleep == slept.sleep
    lock.release(renewed)
    assert lifecycle.read() == beaten
    lifecycle.woke(at(5))
    assert lock.take(holder("b"), at(6), TTL).version == 0


def test_the_file_store_keeps_the_record_outside_every_runs_directory(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = submit_run(store, bundle)
    write_everything(LocalLifecycle(store))
    run_directory = store._run_directory(run_id)
    assert record_path(store).exists()
    assert not [path for path in run_directory.rglob("*") if "lifecycle" in str(path)]
    journal.recover(run_directory)
    assert list(FileEvidence(store.scratch).read_every()) == []
    assert [run.run_id for run in store.runs().runs] == [run_id]


def test_the_table_item_carries_no_index_attribute_and_no_index_lists_it(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    submit_run(dynamo, bundle)
    write_everything(DynamoLifecycle(dynamo))
    items = dynamo.client.scan(TableName=dynamo.table_name, ConsistentRead=True)["Items"]
    mine = [item for item in items if item["sk"]["S"] == "LIFECYCLE"]
    assert [item["pk"]["S"] for item in mine] == ["LIFECYCLE"]
    assert set(mine[0]) == {"pk", "sk", "record", "version", "token"}
    indexed: Any = dynamo.client.scan(
        TableName=dynamo.table_name, IndexName="gsi1", ConsistentRead=False
    )["Items"]
    assert not [item for item in indexed if item["sk"]["S"] == "LIFECYCLE"]
