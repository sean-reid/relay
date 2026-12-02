from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest

from bundle_fixture import Bundle
from records_fixture import T0, submit_run
from relay_domain.advice import AdviceRecord
from relay_store.dynamo import DynamoRecords
from relay_store.errors import DamagedAdviceError, UnknownRunError
from relay_store.local import LocalStore
from relay_store.records import Records

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

ANSWER: dict[str, Any] = {
    "model": "jev-1.14.0",
    "estimates": [
        {"task_id": "rust-implementation", "policy": "small-code@1", "probability": 0.25},
        {"task_id": "rust-implementation", "policy": "top-code@1", "probability": 0.9},
    ],
    "usage": {
        "input_tokens": 510,
        "output_tokens": 7,
        "cost_nanos": 21_420,
        "latency_seconds": 0.8,
        "attempts": 2,
    },
}


def advice_for(run_id: str, **fields: Any) -> AdviceRecord:
    base = {
        "schema_version": "1.0",
        "run_id": run_id,
        "asked_at": T0 + timedelta(seconds=1),
        "wording_version": "1",
    }
    return AdviceRecord.model_validate({**base, **(fields or ANSWER)})


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


def test_a_run_has_no_advice_until_it_is_saved(records: Records, run_id: str) -> None:
    assert records.advice(run_id) is None


def test_an_answer_and_a_reason_each_round_trip(
    records: Records, run_id: str, bundle: Bundle
) -> None:
    other = submit_run(records, bundle, key="key-2")
    answered, refused = advice_for(run_id), advice_for(other, reason="refused")
    assert records.save_advice(answered) is True
    assert records.save_advice(refused) is True
    assert records.advice(run_id) == answered
    assert records.advice(other) == refused


def test_advice_is_written_once(records: Records, run_id: str) -> None:
    first = advice_for(run_id)
    later = advice_for(run_id, reason="deadline")
    assert records.save_advice(first) is True
    assert records.save_advice(later) is False
    assert records.save_advice(first) is False
    assert records.advice(run_id) == first


def test_advice_needs_its_run(records: Records) -> None:
    with pytest.raises(UnknownRunError):
        records.save_advice(advice_for("run-unknown"))


def test_saving_advice_does_not_touch_the_run_or_its_events(records: Records, run_id: str) -> None:
    run, events = records.run(run_id), records.events(run_id)
    records.save_advice(advice_for(run_id))
    assert records.run(run_id) == run
    assert records.events(run_id) == events


def test_local_advice_that_does_not_load_or_is_another_runs_is_damaged(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = submit_run(store, bundle)
    other = submit_run(store, bundle, key="key-2")
    path = store.root / "runs" / run_id / "advice.json"
    path.write_text("{not json", "utf-8")
    with pytest.raises(DamagedAdviceError):
        store.advice(run_id)
    assert store.save_advice(advice_for(run_id)) is False
    path.write_text(advice_for(other).model_dump_json(), "utf-8")
    with pytest.raises(DamagedAdviceError):
        store.advice(run_id)


def test_dynamo_advice_that_does_not_load_or_is_another_runs_is_damaged(
    dynamodb: "DynamoDBClient", table: str, dynamo: DynamoRecords, bundle: Bundle
) -> None:
    run_id = submit_run(dynamo, bundle)
    other = submit_run(dynamo, bundle, key="key-2")
    key = {"pk": {"S": f"RUN#{run_id}"}, "sk": {"S": "ADVICE"}}
    dynamodb.put_item(TableName=table, Item={**key, "record": {"S": "{not json"}})
    with pytest.raises(DamagedAdviceError):
        dynamo.advice(run_id)
    assert dynamo.save_advice(advice_for(run_id)) is False
    stranger = advice_for(other).model_dump_json()
    dynamodb.put_item(TableName=table, Item={**key, "record": {"S": stranger}})
    with pytest.raises(DamagedAdviceError):
        dynamo.advice(run_id)
    dynamodb.put_item(TableName=table, Item={**key, "version": {"N": "1"}})
    with pytest.raises(DamagedAdviceError):
        dynamo.advice(run_id)


def test_the_advice_item_is_invisible_to_run_listing_and_the_run_queries(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    run_id = submit_run(dynamo, bundle)
    dynamo.save_advice(advice_for(run_id))
    assert [run.run_id for run in dynamo.runs().runs] == [run_id]
    assert dynamo.tasks(run_id) == ()
    assert len(dynamo.events(run_id)) == 1
