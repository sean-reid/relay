from typing import Any

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    NoCredentialsError,
    NoRegionError,
    ParamValidationError,
    ReadTimeoutError,
)

import s3_server
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_io import retryable
from relay_store.errors import StoreError, StoreUnavailableError
from relay_store.evidence import DAMAGED, UNAVAILABLE
from relay_store.evidence_s3 import S3Evidence
from relay_store.s3_errors import transient, translate


def refusal(code: str, status: int) -> ClientError:
    response: Any = {
        "Error": {"Code": code, "Message": "x"},
        "ResponseMetadata": {"HTTPStatusCode": status},
    }
    return ClientError(response, "Op")


@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(endpoint_url="http://x"),
        ReadTimeoutError(endpoint_url="http://x"),
        refusal("SlowDown", 503),
        refusal("InternalError", 500),
    ],
)
def test_connection_timeout_and_server_errors_are_unavailable(error: Exception) -> None:
    assert transient(error)
    assert isinstance(translate(error), StoreUnavailableError)


@pytest.mark.parametrize(
    "error",
    [
        NoCredentialsError(),
        NoRegionError(),
        ParamValidationError(report="bad parameter"),
        refusal("AccessDenied", 403),
        refusal("NoSuchBucket", 400),
    ],
)
def test_a_misconfiguration_is_a_store_error_that_is_not_unavailable(error: Exception) -> None:
    assert not transient(error)
    translated = translate(error)
    assert isinstance(translated, StoreError)
    assert not isinstance(translated, StoreUnavailableError)


@pytest.mark.parametrize("status", [500, 502, 503])
def test_dynamodb_server_errors_are_retried_like_throttling(status: int) -> None:
    assert retryable(refusal("InternalServerError", status))
    assert retryable(refusal("SomethingElse", status))
    assert not retryable(refusal("ValidationException", 400))


def test_dynamodb_without_credentials_is_not_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    client = boto3.session.Session(region_name="us-east-1").client(
        "dynamodb",
        endpoint_url=s3_server.closed_endpoint(),
        config=Config(retries={"total_max_attempts": 1}),
    )
    records = DynamoRecords("table", client)
    with pytest.raises(NoCredentialsError):
        records.run("00000000-0000-0000-0000-000000000000")


def test_evidence_that_cannot_be_listed_is_reported_unavailable_not_damaged() -> None:
    store = S3Evidence("bucket", s3_server.client_for(s3_server.closed_endpoint()))
    (found,) = list(store.read_all("11111111-2222-4333-8444-555555555555"))
    assert found.data is None
    assert found.reason == UNAVAILABLE
    assert found.reason != DAMAGED
