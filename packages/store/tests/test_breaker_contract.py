from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from bundle_fixture import Bundle
from records_fixture import T0, submit_run
from relay_domain.breaker import BreakerRecord, Finding, Probe
from relay_store.dynamo import DynamoRecords
from relay_store.errors import DamagedBreakerError, UnknownRunError
from relay_store.local import LocalStore
from relay_store.records import Records

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

HEAD = "c" * 40


def found_for(run_id: str, *probes: Probe, ended: str = "finished") -> BreakerRecord:
    return BreakerRecord.model_validate(
        {
            "run_id": run_id,
            "candidate": HEAD,
            "ended": ended,
            "probes": [probe.model_dump(mode="json") for probe in probes],
            "saved_at": T0 + timedelta(seconds=1),
        }
    )


BROKE = Probe(
    command="pytest -k edge", exit_status=1, finding=Finding.BROKE, detail="x", reproduced=True
)


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


def test_a_run_has_no_breaker_record_until_one_is_saved(records: Records, run_id: str) -> None:
    assert records.breaker(run_id) is None


def test_a_record_round_trips_with_its_probes_in_order(
    records: Records, run_id: str, bundle: Bundle
) -> None:
    other = submit_run(records, bundle, key="key-2")
    asked = found_for(run_id, BROKE, Probe(command="ls", finding=Finding.NOTHING_FOUND))
    assert records.save_breaker(asked) is True
    assert records.save_breaker(found_for(other, ended="capped")) is True
    assert records.breaker(run_id) == asked
    assert [probe.command for probe in asked.probes] == ["pytest -k edge", "ls"]
    capped = records.breaker(other)
    assert capped is not None
    assert capped.ended == "capped"


def test_a_record_is_written_once(records: Records, run_id: str) -> None:
    first = found_for(run_id, BROKE)
    assert records.save_breaker(first) is True
    assert records.save_breaker(found_for(run_id, ended="capped")) is False
    assert records.breaker(run_id) == first


def test_a_record_needs_its_run(records: Records) -> None:
    with pytest.raises(UnknownRunError):
        records.save_breaker(found_for("20261214T000000Z-deadbeef"))


def test_saving_a_record_does_not_touch_the_run_or_its_events(
    records: Records, run_id: str
) -> None:
    run, events = records.run(run_id), records.events(run_id)
    records.save_breaker(found_for(run_id, BROKE))
    assert records.run(run_id) == run
    assert records.events(run_id) == events


def test_a_local_record_that_does_not_load_or_is_another_runs_is_damaged(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = submit_run(store, bundle)
    other = submit_run(store, bundle, key="key-2")
    path = store.root / "runs" / run_id / "breaker.json"
    path.write_text("{not json", "utf-8")
    with pytest.raises(DamagedBreakerError):
        store.breaker(run_id)
    assert store.save_breaker(found_for(run_id)) is False
    path.write_text(found_for(other).model_dump_json(), "utf-8")
    with pytest.raises(DamagedBreakerError):
        store.breaker(run_id)


def test_a_dynamo_record_that_does_not_load_or_is_another_runs_is_damaged(
    dynamodb: "DynamoDBClient", table: str, dynamo: DynamoRecords, bundle: Bundle
) -> None:
    run_id = submit_run(dynamo, bundle)
    other = submit_run(dynamo, bundle, key="key-2")
    key = {"pk": {"S": f"RUN#{run_id}"}, "sk": {"S": "BREAKER"}}
    dynamodb.put_item(TableName=table, Item={**key, "record": {"S": "{not json"}})
    with pytest.raises(DamagedBreakerError):
        dynamo.breaker(run_id)
    assert dynamo.save_breaker(found_for(run_id)) is False
    dynamodb.put_item(
        TableName=table, Item={**key, "record": {"S": found_for(other).model_dump_json()}}
    )
    with pytest.raises(DamagedBreakerError):
        dynamo.breaker(run_id)
    dynamodb.put_item(TableName=table, Item={**key, "version": {"N": "1"}})
    with pytest.raises(DamagedBreakerError):
        dynamo.breaker(run_id)


def test_the_breaker_item_is_invisible_to_run_listing_and_the_run_queries(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    run_id = submit_run(dynamo, bundle)
    dynamo.save_breaker(found_for(run_id, BROKE))
    assert [run.run_id for run in dynamo.runs().runs] == [run_id]
    assert dynamo.tasks(run_id) == ()
    assert len(dynamo.events(run_id)) == 1
