from pathlib import Path

import pytest
from control_fixture import control as control
from control_fixture import rival as rival
from lifecycle_fixture import lifecycle as lifecycle
from lifecycle_fixture import rival_lifecycle as rival_lifecycle
from loop_lock_fixture import lock as lock
from loop_lock_fixture import rival_lock as rival_lock
from outbox_fixture import outbox as outbox
from outbox_fixture import rival_outbox as rival_outbox

from bundle_fixture import Bundle
from cloud_fixtures import cloud as cloud
from cloud_fixtures import cloud_environment as cloud_environment
from cloud_fixtures import cloud_settings as cloud_settings
from cloud_fixtures import dynamo as dynamo
from cloud_fixtures import dynamodb as dynamodb
from cloud_fixtures import dynamodb_endpoint as dynamodb_endpoint
from cloud_fixtures import evidence_bucket as evidence_bucket
from cloud_fixtures import evidence_s3 as evidence_s3
from cloud_fixtures import rival_dynamodb as rival_dynamodb
from cloud_fixtures import s3 as s3
from cloud_fixtures import s3_endpoint as s3_endpoint
from cloud_fixtures import table as table
from relay_store.dynamo import DynamoRecords
from relay_store.local import LocalStore
from relay_store.records import Records
from stack_fixture import run_id as run_id
from stack_fixture import stack as stack


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "store")


@pytest.fixture
def bundle() -> Bundle:
    return Bundle()


@pytest.fixture(params=["local", "dynamodb"])
def records(request: pytest.FixtureRequest) -> Records:
    """The record operations on each store, so one test asserts both."""
    if request.param == "local":
        local: LocalStore = request.getfixturevalue("store")
        return local
    dynamodb_records: DynamoRecords = request.getfixturevalue("dynamo")
    return dynamodb_records
