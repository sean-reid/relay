from pathlib import Path

import pytest
from typer.testing import CliRunner

from relay_cli.main import app
from relay_cli.prepare import prepare
from repo_fixture import Repo

runner = CliRunner()


@pytest.fixture
def prepared(repo: Repo, handoff: Path) -> Path:
    assert prepare(handoff, repo.root).ready
    return handoff


def test_runs_lists_the_file_store_newest_first_and_pages(prepared: Path, tmp_path: Path) -> None:
    store = str(tmp_path / "store")
    ids = []
    for number in range(3):
        result = runner.invoke(
            app, ["submit", str(prepared), "--store", store, "--idempotency-key", f"k{number}"]
        )
        assert result.exit_code == 0, result.output
        ids.append(result.output.split()[1])
    listed = runner.invoke(app, ["runs", "--store", store, "--limit", "2"])
    lines = listed.output.splitlines()
    assert [line.split()[0] for line in lines[:2]] == ids[::-1][:2]
    cursor = lines[2].rsplit(" ", 1)[1]
    last = runner.invoke(app, ["runs", "--store", store, "--limit", "2", "--before", cursor])
    assert [line.split()[0] for line in last.output.splitlines()] == [ids[0]]
    none = runner.invoke(app, ["runs", "--store", store, "--state", "running"])
    assert none.output == ""


def test_runs_rejects_a_limit_outside_the_range(tmp_path: Path) -> None:
    result = runner.invoke(app, ["runs", "--store", str(tmp_path / "s"), "--limit", "500"])
    assert result.exit_code == 2
