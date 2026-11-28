from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.states import TaskState
from relay_domain.summary import RunSummary
from relay_store.local import LocalStore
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


def test_runs_shows_the_summary_of_a_run_that_has_one(prepared: Path, tmp_path: Path) -> None:
    root = tmp_path / "store"
    store = str(root)
    first = runner.invoke(
        app, ["submit", str(prepared), "--store", store, "--idempotency-key", "a"]
    ).output.split()[1]
    second = runner.invoke(
        app, ["submit", str(prepared), "--store", store, "--idempotency-key", "b"]
    ).output.split()[1]
    records = LocalStore(root)
    records.save_summary(
        RunSummary(
            schema_version="1.0",
            run_id=first,
            tasks={**dict.fromkeys(TaskState, 0), TaskState.ACCEPTED: 1},
            attempts=1,
            settled_usd=Decimal("0.01"),
            updated_at=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
        )
    )
    lines = {
        line.split()[0]: line
        for line in runner.invoke(app, ["runs", "--store", store]).output.splitlines()
    }
    assert lines[first].endswith("  1/1 tasks  $0.01")
    assert "tasks" not in lines[second]


def test_runs_rejects_a_limit_outside_the_range(tmp_path: Path) -> None:
    result = runner.invoke(app, ["runs", "--store", str(tmp_path / "s"), "--limit", "500"])
    assert result.exit_code == 2
