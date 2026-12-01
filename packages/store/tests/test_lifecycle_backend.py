from pathlib import Path

import pytest
from lifecycle_fixture import alert_of, at, beat_of, sleep_of

from cloud_fixtures import _client
from relay_store import backend as selection
from relay_store.backend import file_backend, open_backend
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.local_lifecycle import LocalLifecycle


def test_the_file_backend_carries_a_working_lifecycle_store(tmp_path: Path) -> None:
    chosen = file_backend(tmp_path / "store")
    assert isinstance(chosen.lifecycle, LocalLifecycle)
    assert chosen.lifecycle.read() is None
    slept = chosen.lifecycle.sleep(sleep_of(10), at(10))
    assert file_backend(tmp_path / "store").lifecycle.read() == slept


def test_the_store_flag_opens_a_backend_whose_lifecycle_store_works(tmp_path: Path) -> None:
    chosen = open_backend(tmp_path / "store", {})
    assert chosen.lifecycle.beat(beat_of(10)).version == 0


def test_the_cloud_backend_carries_a_working_lifecycle_store(
    table: str, dynamodb_endpoint: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(selection, "dynamodb_client", _client)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    environ = {
        selection.TABLE: table,
        selection.BUCKET: "inputs",
        selection.EVIDENCE_BUCKET: "evidence",
        selection.WORK: str(tmp_path / "work"),
        selection.DYNAMODB_ENDPOINT: dynamodb_endpoint,
    }
    chosen = open_backend(None, environ)
    assert isinstance(chosen.lifecycle, DynamoLifecycle)
    assert chosen.lifecycle.read() is None
    alerted = chosen.lifecycle.alerted(alert_of(10))
    assert open_backend(None, environ).lifecycle.read() == alerted
