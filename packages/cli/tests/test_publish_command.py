from pathlib import Path

import pytest
from typer.testing import CliRunner

from relay_cli.main import app
from relay_cli.prepare import prepare
from repo_fixture import Repo

runner = CliRunner()
CLOUD = {
    "RELAY_TABLE_NAME": "a-table",
    "RELAY_INPUTS_BUCKET": "a-bucket",
    "RELAY_EVIDENCE_BUCKET": "an-evidence-bucket",
}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "home"
    directory.mkdir()
    monkeypatch.setenv("HOME", str(directory))
    return directory


def test_cloud_variables_do_not_change_which_store_runs_reads(
    repo: Repo, handoff: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert prepare(handoff, repo.root).ready
    store = str(tmp_path / "store")
    submitted = runner.invoke(app, ["submit", str(handoff), "--store", store])
    assert submitted.exit_code == 0, submitted.output
    run_id = submitted.output.split()[1]
    for name, value in CLOUD.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("RELAY_STORE", store)
    listed = runner.invoke(app, ["runs"])
    assert listed.exit_code == 0, listed.output
    assert listed.output.split()[0] == run_id


def test_a_publish_refused_for_an_api_url_builds_no_store(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_API_URL", "https://api.example")
    monkeypatch.delenv("RELAY_STORE", raising=False)
    for arguments in (["abcd1234"], ["--requested"]):
        result = runner.invoke(app, ["publish", *arguments])
        assert result.exit_code == 2
        assert "pass --store" in result.output
    assert list(home.iterdir()) == []


def test_requested_refuses_a_run_a_remote_and_the_owner_identity(tmp_path: Path) -> None:
    store = str(tmp_path / "store")
    for arguments in (
        ["--requested", "abcd1234"],
        ["--requested", "--remote", "elsewhere"],
        ["--requested", "--as", "owner"],
        [],
    ):
        result = runner.invoke(app, ["publish", *arguments, "--store", store])
        assert result.exit_code == 2, arguments
    assert not (tmp_path / "store").exists()
