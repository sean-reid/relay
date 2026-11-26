import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse
from uuid import uuid4

import boto3
import pytest
from botocore.config import Config

import s3_server
from bundle_fixture import Bundle
from relay_store.dynamo import DynamoRecords, create_table
from relay_store.local import LocalStore
from relay_store.records import Records
from relay_store.s3 import S3Inputs

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

ENDPOINT_VARIABLE = "RELAY_DYNAMODB_ENDPOINT"
REQUIRE_VARIABLE = "RELAY_REQUIRE_DYNAMODB"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "store")


@pytest.fixture
def bundle() -> Bundle:
    return Bundle()


@pytest.fixture(scope="session")
def s3_endpoint() -> Iterator[str]:
    endpoint = os.environ.get("RELAY_S3_ENDPOINT")
    if not endpoint:
        message = "RELAY_S3_ENDPOINT is not set"
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail(message)
        pytest.skip(message)
    before = s3_server.isolate_environment()
    try:
        s3_server.wait_until_ready(endpoint)
        yield endpoint
    finally:
        s3_server.restore_environment(before)


@pytest.fixture
def s3(s3_endpoint: str, tmp_path: Path) -> Iterator[S3Inputs]:
    client = s3_server.client_for(s3_endpoint)
    bucket = s3_server.make_bucket(client)
    yield S3Inputs(bucket, client, tmp_path / "cache")
    s3_server.drop_bucket(client, bucket)


def _client(endpoint: str) -> "DynamoDBClient":
    session = boto3.session.Session(
        aws_access_key_id="fakeaccesskey",
        aws_secret_access_key="fakesecretkey",
        region_name="us-east-1",
    )
    config = Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2})
    return session.client("dynamodb", endpoint_url=endpoint, config=config)


def _wait_until_serving(endpoint: str) -> None:
    client = _client(endpoint)
    deadline = time.monotonic() + 30
    while True:
        try:
            client.list_tables()
            return
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.25)


@pytest.fixture(scope="session")
def dynamodb_endpoint() -> Iterator[str]:
    endpoint = os.environ.get(ENDPOINT_VARIABLE)
    if not endpoint:
        message = f"{ENDPOINT_VARIABLE} is unset"
        if os.environ.get(REQUIRE_VARIABLE) == "1":
            pytest.fail(f"{message} but {REQUIRE_VARIABLE}=1")
        pytest.skip(message)
    assert urlparse(endpoint).hostname in LOCAL_HOSTS, f"{endpoint} is not a local endpoint"
    with pytest.MonkeyPatch.context() as env:
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN"):
            env.delenv(name, raising=False)
        env.setenv("AWS_CONFIG_FILE", os.devnull)
        env.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
        env.setenv("AWS_EC2_METADATA_DISABLED", "true")
        _wait_until_serving(endpoint)
        yield endpoint


@pytest.fixture
def dynamodb(dynamodb_endpoint: str) -> "DynamoDBClient":
    return _client(dynamodb_endpoint)


@pytest.fixture
def rival_dynamodb(dynamodb_endpoint: str) -> "DynamoDBClient":
    return _client(dynamodb_endpoint)


@pytest.fixture
def table(dynamodb: "DynamoDBClient") -> Iterator[str]:
    name = f"relay-{uuid4().hex}"
    create_table(dynamodb, name)
    yield name
    dynamodb.delete_table(TableName=name)


@pytest.fixture
def dynamo(dynamodb: "DynamoDBClient", table: str) -> DynamoRecords:
    return DynamoRecords(table, dynamodb)


@pytest.fixture(params=["local", "dynamodb"])
def records(request: pytest.FixtureRequest) -> Records:
    """The record operations on each store, so one test asserts both."""
    if request.param == "local":
        local: LocalStore = request.getfixturevalue("store")
        return local
    dynamodb_records: DynamoRecords = request.getfixturevalue("dynamo")
    return dynamodb_records
