"""agentctl estimate over a real file store of past runs, and what review prints from it."""

import hashlib
import json
from pathlib import Path

import pytest
import yaml
from spend_history_fixture import finish
from test_review import make, prepare, slice_repo
from typer.testing import CliRunner

from relay_cli.main import app
from relay_domain.estimate import ESTIMATE_FILE
from relay_domain.routes import TOP_CODE
from relay_domain.states import TaskState
from relay_store.backend import file_backend
from repo_fixture import Repo

runner = CliRunner()
API_SPENDS = ["0.10", "0.20", "0.40", "0.50", "1.20"]


def agentctl(*arguments: str) -> tuple[int, str]:
    done = runner.invoke(app, list(arguments))
    return done.exit_code, done.output


def tree(directory: Path) -> dict[str, str]:
    return {
        path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


@pytest.fixture
def prepared(repo: Repo, tmp_path: Path) -> Path:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    return out


def submit_runs(prepared: Path, store: Path, count: int) -> list[str]:
    ids = []
    for number in range(count):
        code, output = agentctl(
            "submit", str(prepared), "--store", str(store), "--idempotency-key", f"k{number}"
        )
        assert code == 0, output
        ids.append(output.split()[1])
    return ids


@pytest.fixture
def history(prepared: Path, tmp_path: Path) -> Path:
    """Six past runs of the handoff. The `api` task of five finished at the amounts above, one
    of them over two attempts; the sixth was still running with $9 spent. `cli` runs on the same
    tier and kind as `api`; its one finished task on the top tier is no comparison for it."""
    store = tmp_path / "store"
    backend = file_backend(store)
    ids = submit_runs(prepared, store, 6)
    for run_id, spent in zip(ids, API_SPENDS, strict=False):
        split = ["0.05", "0.05"] if spent == "0.10" else [spent]
        finish(backend, run_id, "api", split)
    finish(backend, ids[0], "cli", ["7.00"], route_policy=TOP_CODE)
    finish(backend, ids[5], "api", ["9.00"], TaskState.RUNNING)
    return store


def estimate(prepared: Path, store: Path) -> None:
    code, output = agentctl("estimate", str(prepared), "--store", str(store))
    assert code == 0, output
    assert "agentctl prepare" in output


def test_review_prints_the_range_beside_the_ceiling_and_no_history_where_there_is_none(
    repo: Repo, prepared: Path, history: Path
) -> None:
    estimate(prepared, history)
    prepare(repo, prepared)
    before = tree(prepared)
    code, output = agentctl("review", str(prepared))
    assert code == 0, output
    money = " ".join(output.split("MONEY")[1].split("PUBLICATION")[0].split())
    assert "task api: likely $0.20 to $0.50 of $1.00 budget, from 5 past tasks" in money
    assert "task cli: likely $0.20 to $0.50 of $1.00 budget, from 5 past tasks" in money
    assert "task guide: no history (0 of 5 past tasks of this tier and kind)" in money
    assert "gross ceiling" in money
    assert tree(prepared) == before
    data = json.loads(agentctl("review", str(prepared), "--json")[1])
    found = {task["id"]: task for task in data["money"]["estimate"]["tasks"]}
    assert (found["api"]["low_usd"], found["api"]["high_usd"]) == ("0.20", "0.50")
    assert found["guide"]["low_usd"] is None
    assert found["guide"]["history"] == 0
    assert data["money"]["estimate"]["state"] == "current"


def test_the_range_is_capped_at_the_task_budget(repo: Repo, prepared: Path, history: Path) -> None:
    backend = file_backend(history)
    runs = [item.run_id for item in backend.records.runs(50, None).runs]
    for run_id in runs[:3]:
        finish(backend, run_id, "guide", ["4.00"])
    for run_id in runs[3:5]:
        finish(backend, run_id, "guide", ["5.00"])
    estimate(prepared, history)
    prepare(repo, prepared)
    guide = json.loads(agentctl("review", str(prepared), "--json")[1])["money"]["estimate"][
        "tasks"
    ][2]
    assert guide["id"] == "guide"
    assert (guide["low_usd"], guide["high_usd"]) == ("1.00", "1.00")


def test_review_without_an_estimate_says_none_was_made(prepared: Path) -> None:
    code, output = agentctl("review", str(prepared))
    assert code == 0, output
    assert "No estimate was made" in output
    assert (
        json.loads(agentctl("review", str(prepared), "--json")[1])["money"]["estimate"]["state"]
        == "absent"
    )


def test_a_handoff_with_no_past_runs_has_no_history_for_every_task(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    estimate(prepared, tmp_path / "empty")
    prepare(repo, prepared)
    output = agentctl("review", str(prepared))[1]
    assert output.count("no history (0 of 5") == 3
    assert "likely" not in output


def test_changing_the_handoff_after_estimating_makes_review_report_it_stale(
    repo: Repo, prepared: Path, history: Path
) -> None:
    estimate(prepared, history)
    prepare(repo, prepared)
    run = prepared / "run.yaml"
    manifest = yaml.safe_load(run.read_text())
    manifest["tasks"][0]["model_budget_usd"] = "2.00"
    run.write_text(yaml.safe_dump(manifest))
    prepare(repo, prepared)
    output = agentctl("review", str(prepared), "--json")[1]
    data = json.loads(output)
    assert data["money"]["estimate"]["state"] == "stale"
    assert data["money"]["estimate"]["tasks"] == []
    assert any(ESTIMATE_FILE in reason for reason in data["money"]["estimate"]["reasons"])
    assert "likely" not in agentctl("review", str(prepared))[1]


def test_estimate_refuses_a_directory_without_a_handoff(tmp_path: Path) -> None:
    code, output = agentctl("estimate", str(tmp_path), "--store", str(tmp_path / "s"))
    assert code == 2
    assert "has no run.yaml" in output
