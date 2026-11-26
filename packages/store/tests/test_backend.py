from pathlib import Path

import pytest

from relay_store.backend import Backend, open_backend
from relay_store.dynamo import DynamoRecords
from relay_store.errors import StoreError
from relay_store.local import LocalStore
from relay_store.s3 import S3Inputs


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def test_nothing_set_selects_the_default_file_store(home: Path) -> None:
    chosen = open_backend(None, {})
    assert isinstance(chosen.records, LocalStore)
    assert chosen.records is chosen.inputs
    assert chosen.records.root == home / ".relay" / "store"
    assert chosen.scratch.root == chosen.records.root


def test_the_flag_selects_the_file_store_over_the_environment(tmp_path: Path) -> None:
    environ = {
        "RELAY_STORE": str(tmp_path / "env"),
        "RELAY_TABLE_NAME": "t",
        "RELAY_INPUTS_BUCKET": "b",
    }
    chosen = open_backend(tmp_path / "flag", environ)
    assert isinstance(chosen.records, LocalStore)
    assert chosen.records.root == tmp_path / "flag"


def test_relay_store_selects_the_file_store(tmp_path: Path) -> None:
    chosen = open_backend(None, {"RELAY_STORE": str(tmp_path / "env")})
    assert isinstance(chosen.records, LocalStore)
    assert chosen.records.root == tmp_path / "env"


def test_relay_store_with_the_cloud_variables_is_refused() -> None:
    environ = {"RELAY_STORE": "/x", "RELAY_TABLE_NAME": "t"}
    with pytest.raises(StoreError, match="RELAY_STORE and RELAY_TABLE_NAME"):
        open_backend(None, environ)


@pytest.mark.parametrize(
    ("environ", "missing"),
    [
        ({"RELAY_TABLE_NAME": "table"}, "RELAY_INPUTS_BUCKET"),
        ({"RELAY_INPUTS_BUCKET": "bucket"}, "RELAY_TABLE_NAME"),
    ],
)
def test_one_cloud_variable_without_the_other_names_the_missing_one(
    environ: dict[str, str], missing: str
) -> None:
    with pytest.raises(StoreError, match=f"{missing} is not set"):
        open_backend(None, environ)


def test_empty_cloud_variables_count_as_unset() -> None:
    chosen = open_backend(None, {"RELAY_TABLE_NAME": "", "RELAY_INPUTS_BUCKET": ""})
    assert isinstance(chosen.records, LocalStore)


def test_both_cloud_variables_select_dynamodb_and_s3_with_scratch_under_the_work_root(
    cloud: Backend, tmp_path: Path
) -> None:
    assert isinstance(cloud.records, DynamoRecords)
    assert isinstance(cloud.inputs, S3Inputs)
    assert cloud.scratch.root == tmp_path / "work"
    assert cloud.inputs.cache == tmp_path / "work" / "inputs"
    assert not cloud.scratch.journaled
    cloud.scratch.recover("11111111-2222-4333-8444-555555555555")


def test_the_work_root_defaults_under_the_home_directory(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    chosen = open_backend(None, {"RELAY_TABLE_NAME": "t", "RELAY_INPUTS_BUCKET": "b"})
    assert chosen.scratch.root == home / ".relay" / "work"
