import os
from collections.abc import Iterator
from pathlib import Path

import pytest

import s3_server
from bundle_fixture import Bundle
from relay_store.local import LocalStore
from relay_store.s3 import S3Inputs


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
