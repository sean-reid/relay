from pathlib import Path

import pytest

from bundle_fixture import Bundle
from relay_store import clients
from relay_store.backend import Backend, open_backend
from relay_store.dynamo import DynamoRecords
from relay_store.errors import StoreError
from relay_store.evidence import FileEvidence
from relay_store.evidence_s3 import S3Evidence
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
        "RELAY_EVIDENCE_BUCKET": "e",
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
        ({"RELAY_EVIDENCE_BUCKET": "bucket"}, "RELAY_TABLE_NAME"),
        ({"RELAY_TABLE_NAME": "table", "RELAY_INPUTS_BUCKET": "bucket"}, "RELAY_EVIDENCE_BUCKET"),
        ({"RELAY_TABLE_NAME": "table", "RELAY_EVIDENCE_BUCKET": "bucket"}, "RELAY_INPUTS_BUCKET"),
    ],
)
def test_one_cloud_variable_without_the_other_names_the_missing_one(
    environ: dict[str, str], missing: str
) -> None:
    with pytest.raises(StoreError, match=f"{missing} is not set"):
        open_backend(None, environ)


def test_empty_cloud_variables_count_as_unset() -> None:
    environ = {"RELAY_TABLE_NAME": "", "RELAY_INPUTS_BUCKET": "", "RELAY_EVIDENCE_BUCKET": ""}
    chosen = open_backend(None, environ)
    assert isinstance(chosen.records, LocalStore)
    assert isinstance(chosen.evidence, FileEvidence)


def test_both_cloud_variables_select_dynamodb_and_s3_with_scratch_under_the_work_root(
    cloud: Backend, tmp_path: Path
) -> None:
    assert isinstance(cloud.records, DynamoRecords)
    assert isinstance(cloud.inputs, S3Inputs)
    assert isinstance(cloud.evidence, S3Evidence)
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
    environ = {"RELAY_TABLE_NAME": "t", "RELAY_INPUTS_BUCKET": "b", "RELAY_EVIDENCE_BUCKET": "e"}
    chosen = open_backend(None, environ)
    assert chosen.scratch.root == home / ".relay" / "work"


def _cloud_environ(work: Path, **more: str) -> dict[str, str]:
    return {
        "RELAY_TABLE_NAME": "t",
        "RELAY_INPUTS_BUCKET": "b",
        "RELAY_EVIDENCE_BUCKET": "e",
        "RELAY_WORK": str(work),
        **more,
    }


@pytest.fixture
def aws_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")


@pytest.mark.usefixtures("aws_chain")
def test_an_existing_work_root_is_tightened_to_owner_only(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    work.chmod(0o755)
    open_backend(None, _cloud_environ(work))
    assert work.stat().st_mode & 0o777 == 0o700


@pytest.mark.usefixtures("aws_chain")
def test_a_work_root_that_is_a_symbolic_link_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "work"
    link.symlink_to(target)
    with pytest.raises(StoreError, match=str(link)):
        open_backend(None, _cloud_environ(link))


def test_the_input_cache_directory_is_owner_only(s3: S3Inputs) -> None:
    content = Bundle().store_in(s3)
    s3.input_file(content, "brief.md")
    assert s3.cache.stat().st_mode & 0o777 == 0o700


@pytest.mark.usefixtures("aws_chain")
@pytest.mark.parametrize("name", ["RELAY_AWS_ENDPOINT_DYNAMODB", "RELAY_AWS_ENDPOINT_S3"])
@pytest.mark.parametrize(
    "url",
    [
        "https://dynamodb.us-east-1.amazonaws.com",
        "http://example.com:8000",
        "http://127.0.0.1.example.com",
        "ftp://127.0.0.1",
        "127.0.0.1:8000",
        "http://[::2]:9000",
    ],
)
def test_an_endpoint_override_off_this_machine_is_refused(
    tmp_path: Path, name: str, url: str
) -> None:
    with pytest.raises(StoreError, match=name) as raised:
        open_backend(None, _cloud_environ(tmp_path / "work", **{name: url}))
    assert url not in str(raised.value)


@pytest.mark.usefixtures("aws_chain")
@pytest.mark.parametrize("name", ["RELAY_AWS_ENDPOINT_DYNAMODB", "RELAY_AWS_ENDPOINT_S3"])
@pytest.mark.parametrize(
    "url", ["http://localhost:8000", "https://127.0.0.1:9000", "http://[::1]:1"]
)
def test_an_endpoint_override_on_this_machine_is_accepted(
    tmp_path: Path, name: str, url: str
) -> None:
    chosen = open_backend(None, _cloud_environ(tmp_path / "work", **{name: url}))
    assert isinstance(chosen.records, DynamoRecords)


def test_the_dynamodb_client_builder_reaches_the_endpoint_it_is_given(
    dynamodb_endpoint: str, table: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fakeaccesskey")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fakesecretkey")
    records = DynamoRecords(table, clients.dynamodb_client(dynamodb_endpoint))
    assert records.runs().runs == ()


@pytest.mark.usefixtures("aws_chain")
def test_the_s3_endpoint_override_applies_to_the_evidence_bucket_too(tmp_path: Path) -> None:
    url = "http://localhost:9000"
    chosen = open_backend(None, _cloud_environ(tmp_path / "work", RELAY_AWS_ENDPOINT_S3=url))
    assert isinstance(chosen.evidence, S3Evidence)
    assert chosen.evidence.bucket == "e"
    assert chosen.evidence.client.meta.endpoint_url == url
