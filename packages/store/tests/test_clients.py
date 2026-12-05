from typing import Any

import pytest

from relay_store.clients import (
    Limits,
    dynamodb_client,
    one_session,
    s3_client,
    s3_evidence_client,
)

LIMITS = Limits(connect=1, read=3, attempts=2)


@pytest.fixture(autouse=True)
def region(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")


def test_limits_set_the_timeouts_and_attempts_of_each_client() -> None:
    table: Any = dynamodb_client(limits=LIMITS).meta.config
    assert (table.connect_timeout, table.read_timeout) == (1, 3)
    assert table.retries["total_max_attempts"] == 2
    inputs: Any = s3_client(limits=LIMITS).meta.config
    assert (inputs.connect_timeout, inputs.read_timeout) == (1, 3)
    assert inputs.retries["total_max_attempts"] == 2
    assert inputs.signature_version == "s3v4"
    evidence: Any = s3_evidence_client(limits=LIMITS).meta.config
    assert (evidence.connect_timeout, evidence.read_timeout) == (1, 3)
    assert evidence.retries["total_max_attempts"] == 1


def test_without_limits_the_default_timeouts_stand() -> None:
    table: Any = dynamodb_client().meta.config
    inputs: Any = s3_client().meta.config
    evidence: Any = s3_evidence_client().meta.config
    assert (table.read_timeout, inputs.read_timeout, evidence.read_timeout) == (5, 10, 3)


def test_the_endpoint_keeps_path_addressing_with_limits() -> None:
    config: Any = s3_client("http://127.0.0.1:9", LIMITS).meta.config
    assert config.s3 == {"addressing_style": "path"}
    assert config.read_timeout == 3


def test_a_presigned_put_names_the_regions_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    url = s3_client().generate_presigned_url(
        "put_object", Params={"Bucket": "relay-inputs-test", "Key": "uploads/a"}, ExpiresIn=60
    )
    assert url.startswith("https://relay-inputs-test.s3.us-west-2.amazonaws.com/uploads/a?")


def test_clients_made_inside_one_session_load_their_models_once() -> None:
    with one_session():
        first: Any = s3_client()
        second: Any = s3_evidence_client()
        table: Any = dynamodb_client()
    alone: Any = s3_client()
    assert first._loader is second._loader is table._loader
    assert alone._loader is not first._loader
    assert second.meta.config.read_timeout == 3
    assert first.meta.config.read_timeout == 10
