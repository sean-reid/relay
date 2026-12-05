"""An escalated attempt runs on the escalation's route and draws on the pool, not the task's budget."""

import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripted import ScriptedSandbox, evidence_of, writes
from spend_support import fresh_month, leave

from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Assignment
from relay_domain.escalation import NO_ESCALATION
from relay_domain.evidence import Evidence
from relay_domain.loading import load_yaml
from relay_domain.manifest import Escalation, RunManifest
from relay_domain.results import ResultStatus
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
from relay_worker import RouteError, SdkWorker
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


def worker_with(
    gateway: Serving,
    commit: Callable[[Path, str], str],
    tmp_path: Path,
    sandbox: Any,
    **changes: Any,
) -> SdkWorker:
    source = RunManifest.model_validate(load_yaml(MANIFEST.read_text(encoding="utf-8")) | {})
    return SdkWorker(
        sandbox,
        gateway,
        commit,
        budget=source.budget.model_copy(update=changes.get("budget", {})),
        execution=source.execution.model_copy(update=changes.get("execution", {})),
        month_limit_usd=Decimal("50.00"),
        evidence_dir=tmp_path / "evidence",
        clock=lambda: datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
    )


def test_a_pool_too_small_to_reserve_fails_the_attempt_as_a_spent_budget_naming_the_pool(
    gateway: Serving,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    tiny = Decimal("0.000001")
    block = Escalation(to="top-code@1", task_budget_usd=tiny)

    def behave(tree: Path, out: Path) -> int | None:
        call = sandbox.calls[-1]
        response = httpx.post(
            f"http://127.0.0.1:{call['gateway_port']}/v1/messages",
            json={
                "model": "claude-opus-5-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "hello"}],
            },
            headers={
                "Authorization": f"Bearer {call['env']['RELAY_ATTEMPT_TOKEN']}",
                "anthropic-version": "2023-06-01",
            },
            timeout=30,
        )
        assert response.status_code == 402, response.text
        return 1

    sandbox = ScriptedSandbox(behave)
    worker = worker_with(
        gateway,
        commit,
        tmp_path,
        sandbox,
        budget={"escalation_model_usd": tiny},
        execution={"escalation": block},
    )
    top = replace(assignment, route_policy="top-code@1", rung=1)
    result = worker.work(top)
    assert result.status is ResultStatus.FAILED
    assert result.budget_spent
    assert "the escalation pool has a limit of" in result.summary
    assert f"pool:{top.run_id}" not in result.summary
    record = evidence_of(tmp_path, top)
    assert (record["outcome"], record["refusal_scope"]) == ("out_of_funds", f"pool:{top.run_id}")
    assert record["rung"] == 1


def test_a_rung_above_zero_without_an_escalation_block_is_a_route_error_before_any_sandbox(
    gateway: Serving,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    sandbox = ScriptedSandbox(writes())
    worker = worker_with(gateway, commit, tmp_path, sandbox)
    with pytest.raises(
        RouteError,
        match=NO_ESCALATION,
    ):
        worker.work(replace(assignment, route_policy="top-code@1", rung=1))
    assert sandbox.calls == []
