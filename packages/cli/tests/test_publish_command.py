from pathlib import Path

import pytest
from typer.testing import CliRunner

from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_store.backend import Backend, file_backend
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


def test_cloud_variables_do_not_change_which_store_runs_status_and_report_read(
    repo: Repo, handoff: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert prepare(handoff, repo.root).ready
    monkeypatch.delenv("RELAY_STORE", raising=False)
    submitted = runner.invoke(app, ["submit", str(handoff)])
    assert submitted.exit_code == 0, submitted.output
    assert (home / ".relay" / "store").is_dir()
    run_id = submitted.output.split()[1]
    for name, value in CLOUD.items():
        monkeypatch.setenv(name, value)
    for command in (["runs"], ["status", run_id], ["report", run_id]):
        result = runner.invoke(app, command)
        assert result.exit_code == 0, (command, result.output)
        assert run_id[:8] in result.output


def test_requested_with_cloud_variables_and_an_api_url_goes_to_the_cloud_path(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_API_URL", "https://api.example")
    monkeypatch.delenv("RELAY_STORE", raising=False)
    for name, value in CLOUD.items():
        monkeypatch.setenv(name, value)
    opened: list[Path | None] = []

    def fake_open(store: Path | None) -> Backend:
        opened.append(store)
        return file_backend(home / "elsewhere")

    monkeypatch.setattr("relay_cli.main.open_backend", fake_open)
    result = runner.invoke(app, ["publish", "--requested"])
    assert (result.exit_code, result.output) == (0, "")
    assert opened == [None]


def test_a_publish_refused_for_an_api_url_builds_no_store(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_API_URL", "https://api.example")
    monkeypatch.delenv("RELAY_STORE", raising=False)
    for arguments in (
        ["abcd1234", "--as", "owner"],
        ["abcd1234", "--remote", "x"],
        ["--requested"],
    ):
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
