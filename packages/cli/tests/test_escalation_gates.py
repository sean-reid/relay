"""The escalation pool is part of the ceiling the review screen, the approval status and the submit gate use."""

import json
from pathlib import Path

import pytest
import yaml
from test_handoff_gates import agentctl, queued, squashed
from test_review import make, prepare, slice_repo

from relay_domain.loading import load_yaml
from relay_store.local import LocalStore
from repo_fixture import Repo


def pooled(out: Path, pool: str = "20.00") -> None:
    run = load_yaml((out / "run.yaml").read_text())
    run["execution"]["escalation"] = {"to": "top-code@1", "task_budget_usd": "10.00"}
    run["budget"]["escalation_model_usd"] = pool
    (out / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))


@pytest.fixture
def over(repo: Repo, tmp_path: Path) -> Path:
    slice_repo(repo)
    out = make(repo, tmp_path)
    pooled(out)
    prepare(repo, out)
    return out


def test_review_needs_approval_for_a_pool_that_takes_the_ceiling_over_the_line(
    over: Path, repo: Repo
) -> None:
    code, output = agentctl("review", str(over), "--repo", str(repo.root))
    assert code == 1, output
    assert f"agentctl submit {over} --approve-ceiling 26.00" in output
    assert "gross ceiling $26.00, over the $25 approval line" in output
    document = json.loads(agentctl("review", str(over), "--repo", str(repo.root), "--json")[1])
    assert document["status"] == "needs_approval"
    assert document["money"]["gross_ceiling_usd"] == "26.00"
    assert document["agreeing"]["submit_flags"] == ["--approve-ceiling", "26.00"]


def test_submit_is_refused_without_the_flag_with_the_ceiling_including_the_pool(
    over: Path, tmp_path: Path
) -> None:
    store = tmp_path / "store"
    code, output = agentctl("submit", str(over), "--store", str(store))
    assert code == 1
    flat = squashed(output)
    assert "the gross ceiling is $26.00, over the $25 approval line" in flat
    assert "add --approve-ceiling 26.00" in flat
    assert queued(store) == []


def test_the_total_without_the_pool_does_not_match(over: Path, tmp_path: Path) -> None:
    store = tmp_path / "store"
    code, output = agentctl("submit", str(over), "--store", str(store), "--approve-ceiling", "6.00")
    assert code == 1
    flat = squashed(output)
    assert "does not match" in flat
    assert "the gross ceiling is $26.00" in flat
    assert queued(store) == []


def test_the_right_figure_queues_a_run_whose_record_holds_what_was_approved(
    over: Path, tmp_path: Path
) -> None:
    store = tmp_path / "store"
    code, output = agentctl(
        "submit", str(over), "--store", str(store), "--approve-ceiling", "26.00"
    )
    assert code == 0, output
    (run_id,) = queued(store)
    record = LocalStore(store).run(run_id)
    assert str(record.budget_total_usd) == "26.00"


def test_a_handoff_without_a_pool_keeps_every_figure(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    assert "escalation" not in (out / "run.yaml").read_text()
    code, output = agentctl("review", str(out), "--repo", str(repo.root))
    assert code == 0, output
    assert "gross ceiling $6.00, not over the $25 approval line" in output
    assert "escalation pool" not in output
    preflight = json.loads((out / "preflight.json").read_text())
    assert preflight["run"]["gross_ceiling_usd"] == "6.00"
    store = tmp_path / "store"
    assert agentctl("submit", str(out), "--store", str(store))[0] == 0
    (run_id,) = queued(store)
    assert str(LocalStore(store).run(run_id).budget_total_usd) == "6.00"
