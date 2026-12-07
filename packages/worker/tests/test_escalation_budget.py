"""A spent task budget reaches the controller as the scope the gateway named, through the real
gateway, worker and controller loop against the fake provider."""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import MIDMONTH, SMALL, backend_of, cycles, mid_machine
from loop_harness import Machine, ask
from scripted import REPORT
from slice_support import init_repo, submit_local_slice

from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local import LocalStore
from relay_worker.models import Route

TOP = Route(model="claude-opus-5-5", effort="medium", max_output_tokens=1000, max_turns=60)
ROUTES = {"standard-code@1": SMALL, "grounded-writing@1": SMALL, "top-code@1": TOP}


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


def submit(tmp_path: Path, store: LocalStore, task: str, run: dict[str, str] | None = None) -> str:
    def edit(manifest: dict[str, Any]) -> None:
        manifest["project_id"] = "loop-budget"
        manifest["tasks"] = manifest["tasks"][:1]
        manifest["tasks"][0]["model_budget_usd"] = task
        manifest["execution"]["escalation"] = {"to": "top-code@1", "task_budget_usd": "1.00"}
        manifest["budget"]["escalation_model_usd"] = "2.00"
        manifest["budget"] |= run or {}

    def only_its_check(checks: dict[str, Any]) -> None:
        checks["checks"] = checks["checks"][:1]

    repo = init_repo(tmp_path / "project")
    return submit_local_slice(repo, store, edit, only_its_check, MIDMONTH, unfunded=True)


def test_a_task_budget_the_gateway_refuses_escalates_and_the_dearer_attempt_is_accepted(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    run_id = submit(tmp_path, store, "0.015")
    cycles(machine, 4, routes=ROUTES)
    first, second = machine.evidence(run_id)
    assert (first["outcome"], first["refusal_scope"]) == ("out_of_funds", f"task:{run_id}/api")
    assert first.get("rung", 0) == 0
    assert (second["rung"], second["model"]) == (1, "claude-opus-5-5")
    assert second["refusal_scope"] is None
    (task,) = backend_of(machine).records.tasks(run_id)
    assert (task.state, task.rung, task.attempts) == (TaskState.ACCEPTED, 1, 2)
    attempts = backend_of(machine).records.attempts(run_id, "api")
    assert [(a.state, a.rung) for a in attempts] == [
        (AttemptState.REJECTED, 0),
        (AttemptState.ACCEPTED, 1),
    ]
    assert attempts[0].detail.endswith("the task's budget has a limit of 0.015 USD")


def test_a_run_budget_the_gateway_refuses_fails_the_task_and_never_escalates(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    pool = {"model_usd": "0.02", "verification_model_reserve_usd": "0.001", "total_usd": "1.02"}
    run_id = submit(tmp_path, store, "0.019", pool)
    machine.run(routes=ROUTES, once=True)
    (item,) = machine.evidence(run_id)
    assert item["refusal_scope"] == f"run:{run_id}"
    (task,) = backend_of(machine).records.tasks(run_id)
    assert (task.state, task.rung, task.attempts) == (TaskState.FAILED, 0, 1)
    assert task.blocker.startswith("the run's budget is spent, so no attempt can follow")
    assert backend_of(machine).records.run(run_id).state is RunState.FAILED


def kill_the_first_attempt(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run one attempt whose evidence cannot be finalised after the first write, as if the process
    were killed there, so a provisional record holding the whole task limit is left behind."""
    writes: list[str] = []
    real = os.replace

    def only_the_first(source: Any, target: Any) -> None:
        if "/evidence/" in str(target):
            if writes:
                raise OSError("the process was killed here")
            writes.append(str(target))
        real(source, target)

    def die(call: dict[str, Any]) -> None:
        raise KeyboardInterrupt

    machine.before_post = die
    with monkeypatch.context() as patch:
        patch.setattr("relay_worker.sdk_worker.os.replace", only_the_first)
        machine.run(routes=ROUTES, once=True)
    machine.before_post = lambda call: None


def test_a_task_budget_held_for_a_killed_attempt_with_no_journal_does_not_escalate(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = submit(tmp_path, store, "0.05")
    kill_the_first_attempt(machine, monkeypatch)
    for journal in store.scratch.run_directory(run_id).rglob("*.requests.jsonl"):
        journal.unlink()
    cycles(machine, 6, routes=ROUTES)
    (task,) = backend_of(machine).records.tasks(run_id)
    assert (task.state, task.rung) == (TaskState.FAILED, 0)
    assert task.blocker.startswith(
        "the task's budget is spent, so no attempt can follow (2 attempts ran); "
        "part of it is held for an attempt that was cut off: "
    )
    assert [a.rung for a in backend_of(machine).records.attempts(run_id, "api")] == [0, 0]


def test_a_task_budget_the_attempts_settled_spend_used_up_escalates(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    def asks_again(call: dict[str, Any]) -> None:
        assigned = json.loads(call["files"]["assignment.json"])
        machine.report = dict(REPORT)
        if assigned["model"] == SMALL.model:
            ask(f"http://127.0.0.1:{call['gateway_port']}", call["env"]["RELAY_ATTEMPT_TOKEN"])
            machine.report = {**REPORT, "status": "failed", "summary": "could not do it"}

    machine.after_post = asks_again
    run_id = submit(tmp_path, store, "0.03")
    cycles(machine, 4, routes=ROUTES)
    first, second = machine.evidence(run_id)
    assert (first["refusal_scope"], first["held_nanos"]) == (f"task:{run_id}/api", 0)
    assert first["ledger_nanos"] > 0
    assert second["rung"] == 1
    (task,) = backend_of(machine).records.tasks(run_id)
    assert (task.state, task.rung) == (TaskState.ACCEPTED, 1)


def test_a_candidate_handed_in_before_the_task_budget_refused_a_request_is_accepted_there(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    def asks_again(call: dict[str, Any]) -> None:
        ask(f"http://127.0.0.1:{call['gateway_port']}", call["env"]["RELAY_ATTEMPT_TOKEN"])

    machine.after_post = asks_again
    run_id = submit(tmp_path, store, "0.03")
    cycles(machine, 4, routes=ROUTES)
    (item,) = machine.evidence(run_id)
    assert (item["outcome"], item["refusal_scope"]) == ("candidate", f"task:{run_id}/api")
    (task,) = backend_of(machine).records.tasks(run_id)
    assert (task.state, task.rung, task.attempts) == (TaskState.ACCEPTED, 0, 1)
    assert backend_of(machine).records.run(run_id).state is not RunState.FAILED
