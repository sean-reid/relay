"""agentctl estimate over a real file store of past runs, and what review prints from it."""

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from spend_history_fixture import finish
from test_review import make, prepare, slice_repo
from typer.testing import CliRunner

from relay_cli.estimate import estimate_tasks
from relay_cli.main import app
from relay_cli.prepare import Prepared, load_manifest
from relay_domain.advice import AdviceUsage, PassChanceReply, TierEstimate
from relay_domain.estimate import ESTIMATE_FILE, SpentHistory, SpentRow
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
    of them over two attempts; the sixth was still running with $9 spent."""
    store = tmp_path / "store"
    backend = file_backend(store)
    ids = submit_runs(prepared, store, 6)
    for run_id, spent in zip(ids, API_SPENDS, strict=False):
        split = ["0.05", "0.05"] if spent == "0.10" else [spent]
        finish(backend, run_id, "api", split)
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
    today = datetime.now(UTC).date().isoformat()
    money = " ".join(output.split("MONEY")[1].split("PUBLICATION")[0].split())
    assert (
        f"task api: likely $0.20 to $0.50 of $1.00 budget, from 5 past tasks in the last 6 runs, as of {today}"
        in money
    )
    assert (
        f"task cli: likely $0.20 to $0.50 of $1.00 budget, from 5 past tasks in the last 6 runs, as of {today}"
        in money
    )
    assert (
        "task guide: no history (0 of 5 past tasks of this tier and kind in the last 6 runs)"
        in money
    )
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
    assert output.count("in the last 0 runs)") == 3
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


def estimates(prepared: Path, repo: Repo, store: Path) -> dict[str, dict[str, Any]]:
    estimate(prepared, store)
    prepare(repo, prepared)
    data = json.loads(agentctl("review", str(prepared), "--json")[1])["money"]["estimate"]
    return {task["id"]: task for task in data["tasks"]}


def test_an_escalated_task_counts_its_whole_spend_under_the_tier_it_started_on(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    store = tmp_path / "store"
    backend = file_backend(store)
    ids = submit_runs(prepared, store, 5)
    for number, run_id in enumerate(ids):
        if number < 3:
            finish(backend, run_id, "api", ["0.20"])
        else:
            finish(backend, run_id, "api", ["0.20", "0.80"], escalated_after=1)
    found = estimates(prepared, repo, store)
    assert (found["api"]["low_usd"], found["api"]["high_usd"]) == ("0.20", "1.00")
    assert found["api"]["history"] == 5


def test_failed_tasks_count_and_cancelled_ones_and_unreadable_costs_do_not(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    store = tmp_path / "store"
    backend = file_backend(store)
    ids = submit_runs(prepared, store, 7)
    for run_id in ids[:3]:
        finish(backend, run_id, "api", ["0.10"])
    finish(backend, ids[3], "api", ["0.90"], TaskState.FAILED)
    finish(backend, ids[4], "api", ["0.90"], TaskState.FAILED)
    finish(backend, ids[5], "api", ["5.00"], TaskState.CANCELLED)
    finish(backend, ids[6], "api", ["5.00"], unreadable=True)
    found = estimates(prepared, repo, store)
    assert found["api"]["history"] == 5
    assert (found["api"]["low_usd"], found["api"]["high_usd"]) == ("0.10", "0.90")


def test_a_chance_asked_about_a_tier_is_found_for_a_task_on_an_earlier_version_of_it(
    prepared: Path,
) -> None:
    manifest = load_manifest(prepared / "run.yaml", Prepared(prepared))
    assert manifest is not None
    assert manifest.tasks[0].route_policy == "standard-code@1"
    chances = PassChanceReply(
        wording_version="1",
        asked_at=datetime(2026, 12, 1, tzinfo=UTC),
        model="jev",
        usage=AdviceUsage(
            input_tokens=1, output_tokens=1, cost_nanos=1, latency_seconds=0.1, attempts=1
        ),
        estimates=(
            TierEstimate(task_id=manifest.tasks[0].id, policy="standard-code@2", probability=0.8),
        ),
    )
    found = estimate_tasks(manifest, SpentHistory(runs_read=0, items=()), chances)
    assert found[0].pass_chance == 0.8


def test_documentation_spend_on_an_earlier_version_is_history_for_a_newer_one(
    prepared: Path,
) -> None:
    manifest = load_manifest(prepared / "run.yaml", Prepared(prepared))
    assert manifest is not None
    docs = next(task for task in manifest.tasks if task.route_policy == "grounded-writing@1")
    newer = docs.model_copy(update={"route_policy": "grounded-writing@2"})
    rows = tuple(
        SpentRow(
            run_id=f"run-{number}",
            task_id=docs.id,
            kind=docs.kind,
            route_policy="grounded-writing@1",
            spent_usd=Decimal("0.10"),
        )
        for number in range(5)
    )
    (*_, found) = estimate_tasks(
        manifest.model_copy(update={"tasks": (newer,)}),
        SpentHistory(runs_read=5, items=rows),
    )
    assert (found.history, found.low_usd) == (5, Decimal("0.10"))
