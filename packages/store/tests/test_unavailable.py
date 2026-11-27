import socket
from pathlib import Path

import boto3
import pytest
from botocore.config import Config

import s3_server
from bundle_fixture import Bundle
from relay_store.dynamo import DynamoRecords
from relay_store.errors import StoreError, StoreUnavailableError
from relay_store.s3 import S3Inputs


def closed_endpoint() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def test_s3_that_cannot_be_reached_is_unavailable(tmp_path: Path) -> None:
    inputs = S3Inputs("bucket", s3_server.client_for(closed_endpoint()), tmp_path / "cache")
    with pytest.raises(StoreUnavailableError):
        inputs.open_upload(Bundle().index())


def test_an_s3_deadline_that_has_passed_is_unavailable(tmp_path: Path) -> None:
    inputs = S3Inputs(
        "bucket", s3_server.client_for(closed_endpoint()), tmp_path / "cache", deadline=-1
    )
    with pytest.raises(StoreUnavailableError, match="deadline"):
        inputs.open_upload(Bundle().index())


def test_dynamodb_that_cannot_be_reached_is_unavailable() -> None:
    session = boto3.session.Session(
        aws_access_key_id="fakeaccesskey",
        aws_secret_access_key="fakesecretkey",
        region_name="us-east-1",
    )
    client = session.client(
        "dynamodb",
        endpoint_url=closed_endpoint(),
        config=Config(connect_timeout=1, read_timeout=1, retries={"total_max_attempts": 1}),
    )
    records = DynamoRecords("table", client)
    with pytest.raises(StoreUnavailableError):
        records.run("00000000-0000-0000-0000-000000000000")
    with pytest.raises(StoreUnavailableError):
        records.existing("key", "0" * 64)


def test_unavailable_is_a_store_error() -> None:
    assert issubclass(StoreUnavailableError, StoreError)
