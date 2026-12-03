"""An escalated attempt runs on the escalation's route and draws on the pool, not the task's budget."""

import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from scripted import ScriptedSandbox, evidence_of, writes
from spend_support import fresh_month, leave

from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Assignment
from relay_domain.evidence import Evidence
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_gateway.admission import (
    AttemptBinding,
    escalated_scope,
    month_scope,
    pool_scope,
    run_scope,
    task_scope,
)
from relay_gateway.serve import Serving
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore
from relay_worker import SdkWorker
from relay_worker.models import AssignmentFile
from relay_worker.spend import prior_spend

MANIFEST = Path(__file__).parents[3] / "fixtures/handoffs/local-slice/run.yaml"
USD = 10**9


@pytest.fixture(scope="module")
def manifest() -> RunManifest:
    data = load_yaml(MANIFEST.read_text(encoding="utf-8"))
    data["execution"]["escalation"] = {"to": "top-code@1", "task_budget_usd": "7.00"}
    data["budget"]["escalation_model_usd"] = "30.00"
    return RunManifest.model_validate(data)


def limits_seen(
    make_worker: Callable[..., SdkWorker],
    gateway: Serving,
    assignment: Assignment,
    model: str,
    tokens: int,
) -> dict[str, int]:
    seen: dict[str, int] = {}

    def behave(tree: Path, out: Path) -> int | None:
        binding = AttemptBinding(
            run_id=assignment.run_id,
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            month="2026-11",
            model=model,
            max_output_tokens=tokens,
            rung=assignment.rung,
        )
        for name, scope in zip(("month", "run", "task", "attempt"), binding.scopes, strict=True):
            seen[name] = gateway.ledger.allowance(scope).limit
        return 1

    with pytest.raises(WorkerCrashError):
        make_worker(ScriptedSandbox(behave)).work(assignment)
    return seen


def test_a_rung_zero_attempt_has_the_task_budget_and_the_run_budget(
    make_worker: Callable[..., SdkWorker], gateway: Serving, assignment: Assignment
) -> None:
    seen = limits_seen(make_worker, gateway, assignment, "claude-sonnet-5-5", 16_000)
    assert seen == {"month": 50 * USD, "run": 5 * USD, "task": USD, "attempt": USD}


def test_a_rung_one_attempt_has_the_escalation_budget_and_the_pool(
    make_worker: Callable[..., SdkWorker], gateway: Serving, assignment: Assignment
) -> None:
    top = replace(assignment, route_policy="top-code@1", rung=1)
    seen = limits_seen(make_worker, gateway, top, "claude-opus-5-5", 32_000)
    assert seen == {"month": 50 * USD, "run": 30 * USD, "task": 7 * USD, "attempt": 7 * USD}


def test_a_rung_one_attempt_runs_on_the_target_route_and_records_its_rung(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    sandbox = ScriptedSandbox(writes())
    top = replace(assignment, route_policy="top-code@1", rung=1)
    make_worker(sandbox).work(top)
    (call,) = sandbox.calls
    assert AssignmentFile.model_validate_json(call["files"]["assignment.json"]).model == (
        "claude-opus-5-5"
    )
    assert evidence_of(tmp_path, top)["rung"] == 1


def test_a_rung_zero_attempt_leaves_evidence_without_a_rung(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    make_worker(ScriptedSandbox(writes())).work(assignment)
    assert "rung" not in evidence_of(tmp_path, assignment)


@pytest.fixture
def run_id() -> str:
    return f"esc-{uuid.uuid4().hex[:8]}"


def test_earlier_escalated_spend_counts_toward_the_month_and_the_pool_only(
    gateway: Serving, store: LocalStore, run_id: str
) -> None:
    month = fresh_month()
    leave(store, run_id, "api", 1, settled=100, month=month)
    leave(store, run_id, "api", 2, settled=40, month=month)
    leave(store, run_id, "api", 3, settled=900, held=5, month=month, rung=1)
    leave(store, run_id, "cli", 1, settled=70, month=month, rung=1)
    prior_spend(FileEvidence(store.scratch), run_id, ["api", "cli"], month, print).seed(gateway)

    def settled(scope: str) -> int:
        return gateway.ledger.allowance(scope).settled

    assert settled(month_scope(month)) == 140 + 905 + 70
    assert settled(run_scope(run_id)) == 140
    assert settled(task_scope(run_id, "api")) == 140
    assert settled(task_scope(run_id, "cli")) == 0
    assert settled(pool_scope(run_id)) == 905 + 70
    assert settled(escalated_scope(run_id, "api")) == 905
    assert settled(escalated_scope(run_id, "cli")) == 70


def test_a_run_without_escalated_spend_seeds_no_pool(
    gateway: Serving, store: LocalStore, run_id: str
) -> None:
    month = fresh_month()
    leave(store, run_id, "api", 1, settled=100, month=month)
    spend = prior_spend(FileEvidence(store.scratch), run_id, ["api"], month, print)
    assert (spend.pool_nanos, spend.escalated_nanos) == (0, {})
    spend.seed(gateway)
    with pytest.raises(KeyError):
        gateway.ledger.allowance(pool_scope(run_id))


def test_evidence_of_an_older_worker_still_loads() -> None:
    data: dict[str, Any] = {
        "run_id": "r",
        "task_id": "t",
        "attempt_id": "t-1",
        "number": 1,
        "model": "m",
        "effort": "medium",
        "max_output_tokens": 1,
        "max_turns": 1,
        "outcome": "candidate",
    }
    assert Evidence.model_validate(data).rung == 0
