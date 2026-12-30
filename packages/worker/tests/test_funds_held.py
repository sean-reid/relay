"""A refusal that attempts beside this one cause holds the task; settled spend still fails it."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count
from pathlib import Path
from typing import Any

import httpx
import pytest
from question_support import Ticking
from scripted import REPORT, ScriptedSandbox, evidence_of, writes
from slice_support import init_repo, submit_slice_to

from relay_controller.local import carry
from relay_controller.worker import Assignment
from relay_domain.manifest import RunManifest
from relay_domain.results import ResultStatus
from relay_domain.states import AttemptState, RunState, TaskState
from relay_gateway.admission import pool_scope, run_scope
from relay_gateway.serve import Serving
from relay_store.dynamo import DynamoRecords
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore
from relay_store.records import Records
from relay_worker import SdkWorker
from relay_worker.sdk_worker import FundsHeldError

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
FAILED = {**REPORT, "status": "failed", "summary": "could not do it"}
RUNS = count(1)


def ask(call: dict[str, Any], model: str = "claude-sonnet-5-5") -> int:
    return httpx.post(
        f"http://127.0.0.1:{call['gateway_port']}/v1/messages",
        json={
            "model": model,
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers={"Authorization": f"Bearer {call['token']}", "anthropic-version": "2023-06-01"},
        timeout=30,
    ).status_code


def hold(gateway: Serving, run_id: str, name: str) -> None:
    """A sibling's request reserves all but one nanodollar of the run's funds."""
    ledger = gateway.gateway.ledger
    scope = run_scope(run_id)
    ledger.reserve(name, (scope,), ledger.allowance(scope).limit - 1)
    ledger.mark_sent(name)


def settle(gateway: Serving, name: str, cost: int | None = None) -> None:
    """Settle `name` at `cost`, or at the whole of what it reserved."""
    ledger = gateway.gateway.ledger
    cost = ledger.record(name).reserved if cost is None else cost
    ledger.settle(name, cost, f"provider-{name}")


def outcome(body: dict[str, Any]) -> Callable[[Path, Path], int | None]:
    def behave(tree: Path, out: Path) -> int | None:
        (out / "session.json").write_text(json.dumps({"turns": 1, "subtype": "success"}))
        (out / "result.json").write_text(json.dumps(body))
        return 0

    return behave


def worker_over(
    sandbox: ScriptedSandbox,
    gateway: Serving,
    commit: Callable[[Path, str], str],
    tmp_path: Path,
    manifest: RunManifest,
) -> SdkWorker:
    return SdkWorker(
        sandbox,
        gateway,
        commit,
        budget=manifest.budget,
        execution=manifest.execution,
        month_limit_usd=Decimal("50.00"),
        evidence_dir=tmp_path / "evidence",
        clock=lambda: T0,
    )


def test_an_attempt_refused_only_for_funds_a_sibling_holds_waits_then_runs_once_it_settles(
    gateway: Serving,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    tmp_path: Path,
    manifest: RunManifest,
) -> None:
    work = replace(assignment, run_id=f"held-{next(RUNS)}")
    statuses: list[int] = []

    def first(tree: Path, out: Path) -> int | None:
        hold(gateway, work.run_id, f"sibling-{work.run_id}")
        statuses.append(ask(box[0].current))
        return outcome(FAILED)(tree, out)

    box = [ScriptedSandbox(first)]
    with pytest.raises(FundsHeldError, match="hold part of it"):
        worker_over(box[0], gateway, commit, tmp_path, manifest).work(work)
    assert statuses == [402]
    assert evidence_of(tmp_path, work)["outcome"] == "funds_held"

    settle(gateway, f"sibling-{work.run_id}", cost=1)

    def second(tree: Path, out: Path) -> int | None:
        statuses.append(ask(box[1].current))
        return outcome(FAILED)(tree, out)

    box.append(ScriptedSandbox(second))
    later = replace(work, attempt_id=f"{work.attempt_id}-b")
    result = worker_over(box[1], gateway, commit, tmp_path, manifest).work(later)
    assert statuses == [402, 200]
    assert (result.status, result.budget_spent) == (ResultStatus.FAILED, False)


def test_a_refusal_the_settled_spend_explains_still_fails_the_task_as_spent(
    gateway: Serving,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    tmp_path: Path,
    manifest: RunManifest,
) -> None:
    work = replace(assignment, run_id=f"spent-{next(RUNS)}")

    def behave(tree: Path, out: Path) -> int | None:
        hold(gateway, work.run_id, "earlier")
        settle(gateway, "earlier")
        assert ask(box[0].current) == 402
        return outcome(FAILED)(tree, out)

    box = [ScriptedSandbox(behave)]
    result = worker_over(box[0], gateway, commit, tmp_path, manifest).work(work)
    assert (result.status, result.budget_spent) == (ResultStatus.FAILED, True)
    assert evidence_of(tmp_path, work)["outcome"] == "out_of_funds"


def test_a_candidate_handed_in_before_a_refusal_for_held_funds_is_not_marked_spent(
    gateway: Serving,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    tmp_path: Path,
    manifest: RunManifest,
) -> None:
    work = replace(assignment, run_id=f"kept-{next(RUNS)}")

    def behave(tree: Path, out: Path) -> int | None:
        hold(gateway, work.run_id, f"sibling-{work.run_id}")
        assert ask(box[0].current) == 402
        return writes()(tree, out)

    box = [ScriptedSandbox(behave)]
    result = worker_over(box[0], gateway, commit, tmp_path, manifest).work(work)
    assert (result.status, result.budget_spent) == (ResultStatus.CANDIDATE, False)
    assert result.candidate_commit is not None


def test_an_escalated_attempt_waits_for_pool_funds_a_sibling_holds(
    gateway: Serving,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    tmp_path: Path,
    manifest: RunManifest,
) -> None:
    data = manifest.model_dump(mode="json", exclude_unset=True)
    data["execution"]["escalation"] = {"to": "top-code@1", "task_budget_usd": "7.00"}
    data["budget"]["escalation_model_usd"] = "30.00"
    escalating = RunManifest.model_validate(data)
    work = replace(assignment, run_id=f"pool-{next(RUNS)}", route_policy="top-code@1", rung=1)

    def behave(tree: Path, out: Path) -> int | None:
        ledger = gateway.gateway.ledger
        pool = pool_scope(work.run_id)
        ledger.reserve(f"sibling-{work.run_id}", (pool,), ledger.allowance(pool).limit - 1)
        assert ask(box[0].current, "claude-opus-5-5") == 402
        return outcome(FAILED)(tree, out)

    box = [ScriptedSandbox(behave)]
    with pytest.raises(FundsHeldError):
        worker_over(box[0], gateway, commit, tmp_path, escalating).work(work)
    assert evidence_of(tmp_path, work)["outcome"] == "funds_held"


class Carried:
    """The real worker and gateway under the controller, one task, one attempt of each kind."""

    def __init__(
        self, tmp_path: Path, gateway: Serving, records: Records | None, settles: bool
    ) -> None:
        self.gateway, self.tmp_path, self.settles = gateway, tmp_path, settles
        self.store = LocalStore(tmp_path / "store")
        self.records = records or self.store

        def edit(run: dict[str, Any]) -> None:
            run["tasks"] = run["tasks"][:1]
            run["execution"]["max_semantic_attempts_per_task"] = 2

        self.run_id = submit_slice_to(
            init_repo(tmp_path / "project"),
            self.records,
            self.store,
            edit,
            unfunded=True,
        )
        self.calls = 0

    def carry(self, rounds: int) -> RunState:
        manifest = self.store.manifest(self.records.run(self.run_id).input_revision)
        box: list[ScriptedSandbox] = []

        def behave(tree: Path, out: Path) -> int | None:
            self.calls += 1
            assert self.calls <= rounds, "the loop kept starting attempts"
            if self.calls == 1:
                hold(self.gateway, self.run_id, f"sibling-{self.run_id}")
            elif self.calls == 2 and self.settles:
                settle(self.gateway, f"sibling-{self.run_id}")
            assert ask(box[0].current) == 402
            return outcome(FAILED)(tree, out)

        sandbox = ScriptedSandbox(behave)
        box.append(sandbox)
        return carry(
            self.records,
            self.store,
            self.store.scratch,
            self.run_id,
            lambda workspace: SdkWorker(
                sandbox,
                self.gateway,
                workspace.commit_all,
                budget=manifest.budget,
                execution=manifest.execution,
                month_limit_usd=Decimal("50.00"),
                evidence_dir=self.tmp_path / "evidence",
                evidence=FileEvidence(self.store.scratch),
                clock=lambda: T0,
            ),
            Ticking(),
            pace=lambda _: self.calls >= rounds,
        ).state


@pytest.fixture(params=["file", "dynamodb"])
def records(request: pytest.FixtureRequest) -> Records | None:
    """None for the file store that holds the inputs, else a table on DynamoDB Local."""
    if request.param == "file":
        return None
    client = request.getfixturevalue("dynamodb")
    return DynamoRecords(request.getfixturevalue("table"), client)


def test_a_task_refused_for_a_siblings_funds_is_held_with_nothing_counted(
    tmp_path: Path, gateway: Serving, records: Records | None
) -> None:
    run = Carried(tmp_path, gateway, records, settles=False)
    assert run.carry(rounds=1) is RunState.RUNNING
    (task,) = run.records.tasks(run.run_id)
    assert (task.state, task.semantic_attempts, task.infrastructure_retries) == (
        TaskState.READY,
        0,
        0,
    )
    (attempt,) = run.records.attempts(run.run_id, "api")
    assert attempt.state is AttemptState.CANCELLED
    assert "attempts running at the same time hold part of it" in attempt.detail


def test_held_funds_that_settle_at_their_full_amount_end_the_run_as_budget_spent(
    tmp_path: Path, gateway: Serving, records: Records | None
) -> None:
    run = Carried(tmp_path, gateway, records, settles=True)
    assert run.carry(rounds=3) is RunState.FAILED
    assert run.calls == 2
    (task,) = run.records.tasks(run.run_id)
    assert task.state is TaskState.FAILED
    assert "budget is spent" in task.blocker
