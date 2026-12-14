from collections.abc import Iterator

import pytest
from idp_fixture import FakeIdp
from spend_fixture import NOW_MONTH

from api_server import make_app, serve
from bundle_fixture import Bundle
from cloud_fixtures import cloud as cloud
from cloud_fixtures import cloud_environment as cloud_environment
from cloud_fixtures import cloud_settings as cloud_settings
from cloud_fixtures import dynamodb as dynamodb
from cloud_fixtures import dynamodb_endpoint as dynamodb_endpoint
from cloud_fixtures import evidence_bucket as evidence_bucket
from cloud_fixtures import s3 as s3
from cloud_fixtures import s3_endpoint as s3_endpoint
from cloud_fixtures import table as table
from fake_jev import FakeJev
from relay_api import budget
from relay_store.backend import Backend


@pytest.fixture(autouse=True)
def fixed_month(monkeypatch: pytest.MonkeyPatch) -> None:
    """The route reads the month from one function; every test sees the same current month."""
    monkeypatch.setattr(budget, "current_month", lambda: NOW_MONTH)


@pytest.fixture
def idp() -> Iterator[FakeIdp]:
    with FakeIdp() as server:
        yield server


@pytest.fixture
def api(cloud: Backend, idp: FakeIdp) -> Iterator[str]:
    with serve(make_app(cloud, idp)) as url:
        yield url


@pytest.fixture
def bundle() -> Bundle:
    return Bundle()


@pytest.fixture
def jev() -> Iterator[FakeJev]:
    fake = FakeJev()
    fake.start()
    yield fake
    fake.stop()
