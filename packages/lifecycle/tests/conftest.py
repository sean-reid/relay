import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "support"))

import relay_lifecycle.handler as handler
from cloud_fixtures import cloud_settings as cloud_settings
from cloud_fixtures import dynamodb as dynamodb
from cloud_fixtures import dynamodb_endpoint as dynamodb_endpoint
from cloud_fixtures import evidence_bucket as evidence_bucket
from cloud_fixtures import s3 as s3
from cloud_fixtures import s3_endpoint as s3_endpoint
from cloud_fixtures import table as table
from rig_fixture import rig as rig


@pytest.fixture(autouse=True)
def fresh_environment() -> Iterator[None]:
    handler._held.clear()
    yield
    handler._held.clear()
