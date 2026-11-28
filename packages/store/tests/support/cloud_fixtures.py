"""Fixtures for DynamoDB Local and an S3-compatible server, shared by every package's tests.

A conftest brings them in by name. They skip when RELAY_DYNAMODB_ENDPOINT or RELAY_S3_ENDPOINT
is unset, and fail instead when RELAY_REQUIRE_DYNAMODB or RELAY_REQUIRE_DOCKER is 1.
"""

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
from relay_store import backend as selection
from relay_store.backend import Backend, open_backend
from relay_store.dynamo import DynamoRecords, create_table
from relay_store.evidence_s3 import S3Evidence
from relay_store.s3 import S3Inputs

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

ENDPOINT_VARIABLE = "RELAY_DYNAMODB_ENDPOINT"
REQUIRE_VARIABLE = "RELAY_REQUIRE_DYNAMODB"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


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


@pytest.fixture
def evidence_bucket(s3_endpoint: str) -> Iterator[str]:
    client = s3_server.client_for(s3_endpoint)
    bucket = s3_server.make_bucket(client)
    yield bucket
    s3_server.drop_bucket(client, bucket)


@pytest.fixture
def evidence_s3(s3_endpoint: str, evidence_bucket: str) -> S3Evidence:
    return S3Evidence(evidence_bucket, s3_server.client_for(s3_endpoint))


def _client(endpoint: str, limits: object = None) -> "DynamoDBClient":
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


@pytest.fixture
def cloud_settings(
    table: str,
    s3: S3Inputs,
    evidence_bucket: str,
    dynamodb_endpoint: str,
    s3_endpoint: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, str]:
    """The variables that select DynamoDB Local and the S3 server, not yet set.

    The S3 server's credentials come through the standard chain from the environment.
    DynamoDB Local refuses a key with a hyphen, so its client carries its own.
    """
    monkeypatch.setattr(selection, "dynamodb_client", _client)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", s3_server.ACCESS_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", s3_server.SECRET_KEY)
    monkeypatch.setenv("AWS_DEFAULT_REGION", s3_server.REGION)
    return {
        selection.TABLE: table,
        selection.BUCKET: s3.bucket,
        selection.EVIDENCE_BUCKET: evidence_bucket,
        selection.WORK: str(tmp_path / "work"),
        selection.DYNAMODB_ENDPOINT: dynamodb_endpoint,
        selection.S3_ENDPOINT: s3_endpoint,
    }


@pytest.fixture
def cloud_environment(
    cloud_settings: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    """The same variables, set for the process, so a command selects the cloud store itself."""
    monkeypatch.delenv(selection.STORE, raising=False)
    for name, value in cloud_settings.items():
        monkeypatch.setenv(name, value)
    return cloud_settings


@pytest.fixture
def cloud(cloud_settings: dict[str, str]) -> Backend:
    """DynamoDB Local and the S3 server chosen the way relay-controller chooses them."""
    return open_backend(None, cloud_settings)
