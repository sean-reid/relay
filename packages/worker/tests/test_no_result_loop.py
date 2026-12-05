"""Through the controller: sessions that end with no result count, and crashes do not."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loop_harness import Machine
from loop_harness import machine as machine
from loop_harness import submit as submit
from scripted import ScriptedSandbox

from relay_domain.states import AttemptState, FailureCategory, TaskState
from relay_worker.no_result import NEXT_TIME, SMALLER_STEPS

SESSION = {
    "subtype": "success",
    "is_error": False,
    "turns": 5,
    "errors": [],
    "responses": 5,
    "output_limit_responses": 4,
}


def _ends(session: dict[str, Any] | None, status: int | None) -> Callable[[Path, Path], int | None]:
    def behave(tree: Path, out: Path) -> int | None:
        if session is not None:
            (out / "session.json").write_text(json.dumps(session))
        return status

    return behave


def test_every_attempt_ending_without_a_result_fails_the_task_and_never_asks(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    heard: list[dict[str, Any]] = []

    def behave(tree: Path, out: Path) -> int | None:
        heard.append(json.loads(machine.sandbox.calls[-1]["files"]["assignment.json"]))
        return _ends(SESSION, 1)(tree, out)

    machine.sandbox = ScriptedSandbox(behave)
    machine.run()
    machine.run()

    attempts = machine.store.attempts(run_id, "api")
    assert [a.state for a in attempts] == [AttemptState.REJECTED, AttemptState.REJECTED]
    assert {a.failure_category for a in attempts} == {FailureCategory.SEMANTIC}
    assert "4 of 5 responses stopped at the output limit" in attempts[0].detail
    assert machine.store.questions(run_id) == ()
    (task,) = [t for t in machine.store.tasks(run_id) if t.task_id == "api"]
    assert task.state is TaskState.FAILED
    assert heard[0]["notes"] == []
    assert heard[1]["notes"] == [NEXT_TIME]
    lines = [line for entry in heard[1]["feedback"] for line in entry["lines"]]
    assert any("4 of 5 responses" in line for line in lines)
    assert [e["outcome"] for e in machine.evidence(run_id)] == ["failed", "failed"]


def test_a_killed_attempt_is_an_infrastructure_retry(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    machine.sandbox = ScriptedSandbox(_ends(None, 137))
    machine.run()
    attempts = machine.store.attempts(run_id, "api")
    assert attempts
    assert {a.failure_category for a in attempts} == {FailureCategory.INFRASTRUCTURE}


CUT = SESSION | {
    "is_error": True,
    "errors": ["the reply was cut off"],
    "reply_error": "max_output_tokens",
    "last_stop": "max_tokens",
}


def test_a_cut_reply_is_a_counted_failed_attempt_and_its_feedback_reaches_the_next(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    heard: list[dict[str, Any]] = []

    def behave(tree: Path, out: Path) -> int | None:
        heard.append(json.loads(machine.sandbox.calls[-1]["files"]["assignment.json"]))
        return _ends(CUT, 1)(tree, out)

    machine.sandbox = ScriptedSandbox(behave)
    machine.run()
    machine.run()

    attempts = machine.store.attempts(run_id, "api")
    assert [a.state for a in attempts] == [AttemptState.REJECTED, AttemptState.REJECTED]
    assert {a.failure_category for a in attempts} == {FailureCategory.SEMANTIC}
    (task,) = [t for t in machine.store.tasks(run_id) if t.task_id == "api"]
    assert (task.state, task.semantic_attempts, task.infrastructure_retries) == (
        TaskState.FAILED,
        2,
        0,
    )
    lines = [line for entry in heard[1]["feedback"] for line in entry["lines"]]
    assert any("a single reply was longer than the" in line for line in lines)
    assert heard[1]["notes"] == [SMALLER_STEPS]
    assert [e["outcome"] for e in machine.evidence(run_id)] == ["failed", "failed"]
