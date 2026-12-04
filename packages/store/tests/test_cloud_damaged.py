"""A stored record or manifest that does not load raises a damage error, on DynamoDB and S3."""

import json

import pytest

from bundle_fixture import Bundle
from records_fixture import damage_run, make_task, submit_run
from relay_store.dynamo import DynamoRecords
from relay_store.errors import DamagedManifestError, DamagedRecordError
from relay_store.reading import list_runs
from relay_store.records import every_run
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker


def manifest_key(content: str) -> str:
    return f"inputs/{content}/manifest.json"


def stored_manifest(s3: S3Inputs, content: str) -> dict[str, object]:
    body = s3.client.get_object(Bucket=s3.bucket, Key=manifest_key(content))["Body"].read()
    found: dict[str, object] = json.loads(body)
    return found


def put(s3: S3Inputs, content: str, data: bytes) -> None:
    s3.client.put_object(Bucket=s3.bucket, Key=manifest_key(content), Body=data)


def test_a_manifest_with_a_field_this_release_lacks_is_damaged_and_newer(
    s3: S3Inputs, bundle: Bundle
) -> None:
    content = bundle.store_in(s3)
    manifest = stored_manifest(s3, content)
    put(s3, content, json.dumps({**manifest, "from_a_newer_release": True}).encode())
    with pytest.raises(DamagedManifestError) as caught:
        s3.manifest(content)
    assert caught.value.newer is True


def test_a_manifest_that_does_not_parse_is_damaged_and_not_newer(
    s3: S3Inputs, bundle: Bundle
) -> None:
    content = bundle.store_in(s3)
    put(s3, content, b"{")
    with pytest.raises(DamagedManifestError) as caught:
        s3.manifest(content)
    assert caught.value.newer is False


def test_a_manifest_that_is_not_the_indexed_one_is_damaged_and_not_newer(
    s3: S3Inputs, bundle: Bundle
) -> None:
    content = bundle.store_in(s3)
    manifest = stored_manifest(s3, content)
    put(s3, content, json.dumps({**manifest, "project_id": "another-project"}).encode())
    with pytest.raises(DamagedManifestError) as caught:
        s3.manifest(content)
    assert caught.value.newer is False


def test_events_and_tasks_that_do_not_load_are_damaged_records(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    run_id = submit_run(dynamo, bundle)
    make_task(dynamo, run_id)
    for prefix, name in (("EVENT#", "event"), ("TASK#", "record")):
        for item in dynamo._query(run_id, prefix, 1e12):
            item[name] = {"S": "{"}
            dynamo.client.put_item(TableName=dynamo.table_name, Item=item)
    with pytest.raises(DamagedRecordError):
        dynamo.events(run_id)
    with pytest.raises(DamagedRecordError):
        dynamo.tasks(run_id)


def test_a_run_record_that_does_not_load_is_skipped_by_the_listing_and_named(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    good = submit_run(dynamo, bundle, "key-1")
    bad = submit_run(dynamo, bundle, "key-2")
    damage_run(dynamo, bad)
    runs, damaged = list_runs(dynamo, None)
    assert [run.run_id for run in runs] == [good]
    assert damaged == [bad]
    with pytest.raises(DamagedRecordError):
        dynamo.run(bad)


def test_every_run_passes_each_run_it_skips_to_the_caller(
    dynamo: DynamoRecords, bundle: Bundle
) -> None:
    good = submit_run(dynamo, bundle, "key-1")
    bad = submit_run(dynamo, bundle, "key-2")
    damage_run(dynamo, bad)
    skipped: list[str] = []
    assert [run.run_id for run in every_run(dynamo, skipped.append)] == [good]
    assert skipped == [bad]
