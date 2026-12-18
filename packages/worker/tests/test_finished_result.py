"""A candidate a worker handed in is kept when a later request is refused for funds."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from question_support import Ticking
from scripted import REPORT, ScriptedSandbox, evidence_of, head, revoked, writes
from slice_support import init_repo, submit_local_slice

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.worker import Assignment
from relay_domain.manifest import Escalation, RunManifest
from relay_domain.results import ResultStatus
from relay_domain.states import AttemptState, RunState, TaskState
from relay_gateway.serve import Serving
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore
from relay_worker import SdkWorker
from relay_worker.sdk_worker import MonthClosedError

TINY = Decimal("0.000001")
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
MODELS = {0: "claude-sonnet-5-5", 1: "claude-opus-5-5"}


def refused(sandbox: ScriptedSandbox, rung: int) -> None:
    call = sandbox.calls[-1]
    response = httpx.post(
        f"http://127.0.0.1:{call['gateway_port']}/v1/messages",
        json={
            "model": MODELS[rung],
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers={
            "Authorization": f"Bearer {call['token']}",
            "anthropic-version": "2023-06-01",
        },
        timeout=30,
    )
    assert response.status_code == 402, response.text


def finishes_then_is_refused(
    sandbox_of: Callable[[], ScriptedSandbox], rung: int = 0, report: object = REPORT
) -> Callable[[Path, Path], int | None]:
    def behave(tree: Path, out: Path) -> int | None:
        refused(sandbox_of(), rung)
        return writes(report)(tree, out)

    return behave


class Funds:
    """What each scope's limit is set to; the one named is too small to pay for a request."""

    def __init__(self, manifest: RunManifest, scope: str) -> None:
        self.scope = scope
        self.rung = 1 if scope in ("pool", "escalated") else 0
        budget = manifest.budget.model_copy(
            update={
                "model_usd": TINY if scope == "run" else manifest.budget.model_usd,
                "escalation_model_usd": TINY if scope == "pool" else Decimal("30.00"),
            }
        )
        block = Escalation(
            to="top-code@1", task_budget_usd=TINY if scope == "escalated" else Decimal("7.00")
        )
        self.budget = budget
        self.execution = manifest.execution.model_copy(update={"escalation": block})
        self.month = TINY if scope == "month" else Decimal("50.00")
        self.task_usd = TINY if scope == "task" else None

    def assignment(self, assignment: Assignment) -> Assignment:
        work = assignment
        if self.task_usd is not None:
            work = replace(
                work, task=work.task.model_copy(update={"model_budget_usd": self.task_usd})
            )
        if self.rung:
            work = replace(work, route_policy="top-code@1", rung=1)
        return replace(work, run_id=f"{self.scope}-{assignment.attempt_id}")


@pytest.fixture
def build(
    gateway: Serving, commit: Callable[[Path, str], str], tmp_path: Path, manifest: RunManifest
) -> Callable[..., tuple[SdkWorker, Funds]]:
    def make(
        sandbox: Any, scope: str, commit_with: Any = None, **options: Any
    ) -> tuple[SdkWorker, Funds]:
        funds = Funds(manifest, scope)
        worker = SdkWorker(
            sandbox,
            gateway,
            commit_with or commit,
            budget=funds.budget,
            execution=funds.execution,
            month_limit_usd=funds.month,
            evidence_dir=tmp_path / "evidence",
            clock=lambda: T0,
            **options,
        )
        return worker, funds

    return make


@pytest.mark.parametrize("scope", ["task", "run", "pool", "escalated"])
def test_a_finished_candidate_survives_a_refusal_and_says_the_budget_is_spent(
    build: Callable[..., tuple[SdkWorker, Funds]],
    gateway: Serving,
    upstream: tuple[Any, str],
    assignment: Assignment,
    tmp_path: Path,
    scope: str,
) -> None:
    fake, _ = upstream
    fake.requests.clear()
    box: list[ScriptedSandbox] = []
    rung = 1 if scope in ("pool", "escalated") else 0
    sandbox = ScriptedSandbox(finishes_then_is_refused(lambda: box[0], rung))
    box.append(sandbox)
    worker, funds = build(sandbox, scope)
    work = funds.assignment(assignment)
    before = head(work.tree)
    result = worker.work(work)
    assert result.status is ResultStatus.CANDIDATE
    assert result.budget_spent
    assert result.candidate_commit == head(work.tree) != before
    record = evidence_of(tmp_path, work)
    assert (record["outcome"], record["commit"]) == ("candidate", result.candidate_commit)
    assert (record["refusal_reason"], record["refusal_scope"].split(":")[0]) == (
        "funds",
        {"task": "task", "run": "run", "pool": "pool", "escalated": "escalated"}[scope],
    )
    assert "the model budget ran out" in record["detail"]
    assert (record["requests"], record["refused"], record["held_nanos"]) == (0, 1, 0)
    assert fake.sent() == []
    assert revoked(gateway, sandbox)


@pytest.mark.parametrize(
    "report",
    [
        {**REPORT, "status": "failed", "summary": "could not do it"},
        {**REPORT, "status": "blocked", "summary": "stuck"},
    ],
    ids=["failed", "blocked"],
)
def test_a_report_without_a_candidate_beside_a_refusal_is_as_it_was(
    build: Callable[..., tuple[SdkWorker, Funds]],
    assignment: Assignment,
    tmp_path: Path,
    report: Any,
) -> None:
    box: list[ScriptedSandbox] = []
    sandbox = ScriptedSandbox(finishes_then_is_refused(lambda: box[0], 0, report))
    box.append(sandbox)
    worker, funds = build(sandbox, "task")
    work = funds.assignment(assignment)
    before = head(work.tree)
    result = worker.work(work)
    assert (result.status, result.candidate_commit, result.budget_spent) == (
        ResultStatus.FAILED,
        None,
        True,
    )
    assert "the task's budget has a limit of" in result.summary
    assert head(work.tree) == before
    assert evidence_of(tmp_path, work)["outcome"] == "out_of_funds"


def test_a_candidate_that_cannot_be_committed_beside_a_refusal_is_as_it_was(
    build: Callable[..., tuple[SdkWorker, Funds]], assignment: Assignment, tmp_path: Path
) -> None:
    def cannot(tree: Path, message: str) -> str:
        raise RuntimeError("the index is locked")

    box: list[ScriptedSandbox] = []
    sandbox = ScriptedSandbox(finishes_then_is_refused(lambda: box[0]))
    box.append(sandbox)
    worker, funds = build(sandbox, "task", commit_with=cannot)
    work = funds.assignment(assignment)
    result = worker.work(work)
    assert (result.status, result.candidate_commit, result.budget_spent) == (
        ResultStatus.FAILED,
        None,
        True,
    )
    assert evidence_of(tmp_path, work)["outcome"] == "out_of_funds"


def test_a_finished_candidate_beside_the_months_refusal_is_kept_and_the_loop_is_told(
    build: Callable[..., tuple[SdkWorker, Funds]], assignment: Assignment, tmp_path: Path
) -> None:
    told: list[str] = []
    box: list[ScriptedSandbox] = []
    sandbox = ScriptedSandbox(finishes_then_is_refused(lambda: box[0]))
    box.append(sandbox)
    worker, funds = build(sandbox, "month", month_ends_attempt=True, month_closed=told.append)
    work = funds.assignment(assignment)
    result = worker.work(work)
    assert (result.status, result.budget_spent) == (ResultStatus.CANDIDATE, False)
    assert told == ["2026-11"]
    record = evidence_of(tmp_path, work)
    assert (record["outcome"], record["refusal_scope"]) == ("candidate", "month:2026-11")


def test_a_report_without_a_candidate_beside_the_months_refusal_still_ends_the_attempt(
    build: Callable[..., tuple[SdkWorker, Funds]], assignment: Assignment, tmp_path: Path
) -> None:
    told: list[str] = []
    box: list[ScriptedSandbox] = []
    report = {**REPORT, "status": "failed", "summary": "could not do it"}
    sandbox = ScriptedSandbox(finishes_then_is_refused(lambda: box[0], 0, report))
    box.append(sandbox)
    worker, funds = build(sandbox, "month", month_ends_attempt=True, month_closed=told.append)
    work = funds.assignment(assignment)
    with pytest.raises(MonthClosedError):
        worker.work(work)
    assert told == []
    assert evidence_of(tmp_path, work)["outcome"] == "month_closed"


class Through:
    """The real worker and gateway under the controller, with a sandbox that writes the file the
    task's check looks for and then asks once more than the budget pays for."""

    def __init__(
        self,
        tmp_path: Path,
        gateway: Serving,
        scope: str,
        contents: list[str],
        *,
        escalation: bool = True,
    ) -> None:
        self.scope, self.contents, self.gateway = scope, contents, gateway
        self.store = LocalStore(tmp_path / "store")

        def edit(run: dict[str, Any]) -> None:
            run["tasks"] = run["tasks"][:1]
            if scope == "task":
                run["tasks"][0]["model_budget_usd"] = "0.000001"
            run["execution"]["max_semantic_attempts_per_task"] = 1
            if escalation:
                run["execution"]["escalation"] = {
                    "to": "top-code@1",
                    "task_budget_usd": "7.00",
                    "max_attempts": 1,
                }
                run["budget"]["escalation_model_usd"] = "30.00"

        self.run_id = submit_local_slice(
            init_repo(tmp_path / "project"), self.store, edit, unfunded=True
        )
        self.tmp_path = tmp_path
        self.closed: list[str] = []
        self.calls = 0

    def carry(self, month: Decimal = Decimal("50.00"), month_ends: bool = False) -> Any:
        manifest = self.store.manifest(self.store.run(self.run_id).input_revision)
        box: list[ScriptedSandbox] = []

        def behave(tree: Path, out: Path) -> int | None:
            text = self.contents[min(self.calls, len(self.contents) - 1)]
            if self.calls == 0:
                refused(box[0], 0)
            self.calls += 1
            (tree / "src").mkdir(exist_ok=True)
            (tree / "src/api.txt").write_text(text)
            (out / "session.json").write_text(json.dumps({"turns": 1, "subtype": "success"}))
            (out / "result.json").write_text(json.dumps(REPORT))
            return 0

        sandbox = ScriptedSandbox(behave)
        box.append(sandbox)
        return carry(
            *seam(self.store),
            self.run_id,
            lambda workspace: SdkWorker(
                sandbox,
                self.gateway,
                workspace.commit_all,
                budget=manifest.budget,
                execution=manifest.execution,
                month_limit_usd=month,
                evidence_dir=self.tmp_path / "evidence",
                evidence=FileEvidence(self.store.scratch),
                clock=lambda: T0,
                month_ends_attempt=month_ends,
                month_closed=self.closed.append,
            ),
            Ticking(),
            pace=lambda _: bool(self.closed),
        )

    def task(self) -> Any:
        (found,) = self.store.tasks(self.run_id)
        return found

    def attempts(self) -> Any:
        return self.store.attempts(self.run_id, "api")


def test_a_task_whose_candidate_passes_is_accepted_though_its_budget_ran_out(
    tmp_path: Path, gateway: Serving
) -> None:
    run = Through(tmp_path, gateway, "task", ["reach\n"])
    assert run.carry().state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.attempts, task.rung) == (TaskState.ACCEPTED, 1, 0)
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.ACCEPTED


def test_a_task_whose_candidate_fails_ends_on_the_budget_that_ran_out(
    tmp_path: Path, gateway: Serving
) -> None:
    run = Through(tmp_path, gateway, "task", ["nothing\n"], escalation=False)
    assert run.carry().state is RunState.FAILED
    task = run.task()
    assert (task.state, task.attempts, task.rung) == (TaskState.FAILED, 1, 0)
    assert task.blocker.startswith(
        "the task's budget is spent, so no attempt can follow (1 attempt ran): "
    )
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.REJECTED


def test_a_task_whose_candidate_fails_escalates_to_the_dearer_tier(
    tmp_path: Path, gateway: Serving
) -> None:
    run = Through(tmp_path, gateway, "task", ["nothing\n", "reach\n"])
    assert run.carry().state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.rung, task.attempts) == (TaskState.ACCEPTED, 1, 2)
    assert [a.rung for a in run.attempts()] == [0, 1]


def test_a_candidate_that_passes_beside_the_months_limit_is_accepted_and_nothing_new_starts(
    tmp_path: Path, gateway: Serving
) -> None:
    run = Through(tmp_path, gateway, "month", ["reach\n"])
    assert run.carry(month=TINY, month_ends=True).state is RunState.PUBLISHING
    assert run.closed == ["2026-11"]
    assert run.task().state is TaskState.ACCEPTED


def test_a_candidate_that_fails_beside_the_months_limit_counts_as_an_attempt_and_nothing_new_starts(
    tmp_path: Path, gateway: Serving
) -> None:
    run = Through(tmp_path, gateway, "month", ["nothing\n", "reach\n"])
    assert run.carry(month=TINY, month_ends=True).state is RunState.RUNNING
    assert run.closed == ["2026-11"]
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.REJECTED
    task = run.task()
    assert (task.state, task.attempts, task.rung) == (TaskState.READY, 1, 1)
    assert run.calls == 1


def beside_another_attempt(
    sandbox_of: Callable[[], ScriptedSandbox], gateway: Serving, report: object
) -> Callable[[Path, Path], int | None]:
    """A sandbox whose request is refused for the month's funds while another request holds them."""

    def behave(tree: Path, out: Path) -> int | None:
        scope = f"month:{T0.strftime('%Y-%m')}"
        ledger = gateway.gateway.ledger
        ledger.reserve(f"beside-{id(behave)}", (scope,), ledger.allowance(scope).limit - 1)
        try:
            refused(sandbox_of(), 0)
        finally:
            ledger.release_unsent(f"beside-{id(behave)}")
        return writes(report)(tree, out)

    return behave


def month_worker(
    sandbox: Any,
    gateway: Serving,
    commit: Callable[[Path, str], str],
    tmp_path: Path,
    manifest: RunManifest,
    told: list[str],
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
        month_ends_attempt=True,
        month_closed=told.append,
    )


def test_a_refusal_for_funds_another_attempt_holds_ends_the_attempt_as_a_soft_month_refusal(
    gateway: Serving,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    tmp_path: Path,
    manifest: RunManifest,
) -> None:
    told: list[str] = []
    box: list[ScriptedSandbox] = []
    report = {**REPORT, "status": "failed", "summary": "could not do it"}
    sandbox = ScriptedSandbox(beside_another_attempt(lambda: box[0], gateway, report))
    box.append(sandbox)
    worker = month_worker(sandbox, gateway, commit, tmp_path, manifest, told)
    with pytest.raises(MonthClosedError) as closed:
        worker.work(assignment)
    assert closed.value.settled_short is False
    assert told == []


def test_a_candidate_beside_a_refusal_for_funds_another_attempt_holds_does_not_close_the_month(
    gateway: Serving,
    commit: Callable[[Path, str], str],
    assignment: Assignment,
    tmp_path: Path,
    manifest: RunManifest,
) -> None:
    told: list[str] = []
    box: list[ScriptedSandbox] = []
    sandbox = ScriptedSandbox(beside_another_attempt(lambda: box[0], gateway, REPORT))
    box.append(sandbox)
    worker = month_worker(sandbox, gateway, commit, tmp_path, manifest, told)
    result = worker.work(assignment)
    assert result.status is ResultStatus.CANDIDATE
    assert told == []
