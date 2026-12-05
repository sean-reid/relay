"""Through the real worker and the controller loop: a crash the same request repeats ends the task,
and the failures of the provider are waited out."""

import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from loop_harness import Machine
from loop_harness import machine as machine
from loop_harness import submit as submit
from scripted import ScriptedSandbox

from relay_controller.crashes import CUT_OFF
from relay_controller.enduring import NOTICE_REASON, REPEATED_REASON
from relay_controller.notices import NOTICES
from relay_domain.states import AttemptState, TaskState


def _session(status: int | None, errors: list[str]) -> Callable[[Path, Path], int | None]:
    def behave(tree: Path, out: Path) -> int | None:
        session = {"subtype": "success", "is_error": True, "errors": errors, "turns": 1}
        (out / "session.json").write_text(json.dumps(session | {"api_error_status": status}))
        return 1

    return behave


def _notices(machine: Machine) -> list[dict[str, Any]]:
    path = machine.store.scratch.root / NOTICES
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _task(machine: Machine, run_id: str) -> Any:
    (found,) = [t for t in machine.store.tasks(run_id) if t.task_id == "api"]
    return found


def _cycle(machine: Machine, **options: Any) -> None:
    machine.clock.jump(timedelta(hours=2))
    machine.run(**options)


def test_a_route_that_does_not_exist_fails_the_task_at_the_second_attempt_with_one_notice(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    _cycle(machine, routes={})
    assert _task(machine, run_id).state is TaskState.READY
    assert _notices(machine) == []
    _cycle(machine, routes={})
    task = _task(machine, run_id)
    assert (task.state, task.attempts, task.semantic_attempts) == (TaskState.FAILED, 2, 0)
    assert task.blocker == (
        "the same failure ended the last 2 attempts: no route for policy standard-code@1; "
        "the known ones are"
    )
    (notice,) = _notices(machine)
    assert (notice["task_id"], notice["reason"], notice["count"]) == ("api", REPEATED_REASON, 2)
    assert {a.state for a in machine.store.attempts(run_id, "api")} == {AttemptState.CRASHED}
    _cycle(machine, routes={})
    assert len(_notices(machine)) == 1


@pytest.mark.parametrize("answered", [429, 500, 529])
def test_ten_attempts_in_a_row_that_the_provider_failed_do_not_fail_the_task(
    machine: Machine, submit: Callable[..., str], answered: int
) -> None:
    run_id = submit("one")
    machine.sandbox = ScriptedSandbox(_session(answered, []))
    for _ in range(10):
        _cycle(machine)
        assert _task(machine, run_id).state is TaskState.READY
    attempts = machine.store.attempts(run_id, "api")
    assert len(attempts) == 10
    assert all(a.detail.startswith(CUT_OFF) for a in attempts)
    assert f"answered {answered}" in attempts[0].detail
    assert _task(machine, run_id).infrastructure_retries == 10
    assert {n["reason"] for n in _notices(machine)} == {NOTICE_REASON}


def test_a_request_the_provider_refuses_as_malformed_fails_the_task_at_the_second_attempt(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    machine.sandbox = ScriptedSandbox(_session(400, ["ResultError: prompt is too long"]))
    for _ in range(2):
        _cycle(machine)
    task = _task(machine, run_id)
    assert task.state is TaskState.FAILED
    assert task.blocker == (
        "the same failure ended the last 2 attempts: "
        "the agent exited with status 1: prompt is too long"
    )
    assert [n["reason"] for n in _notices(machine)] == [REPEATED_REASON]


def test_an_attempt_killed_at_its_time_limit_is_waited_out(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    machine.sandbox = ScriptedSandbox(lambda tree, out: None)
    for _ in range(5):
        _cycle(machine)
        assert _task(machine, run_id).state is TaskState.READY
    assert all(a.detail.startswith(CUT_OFF) for a in machine.store.attempts(run_id, "api"))


@pytest.mark.parametrize(
    ("status", "kind"), [(529, "overloaded_error"), (401, "authentication_error")]
)
def test_ten_attempts_a_provider_that_is_away_or_refuses_the_key_failed_do_not_fail_the_task(
    machine: Machine, submit: Callable[..., str], status: int, kind: str
) -> None:
    run_id = submit("one")
    machine.fake.failing = (status, kind)
    for _ in range(10):
        _cycle(machine)
        assert _task(machine, run_id).state is TaskState.READY
    attempts = machine.store.attempts(run_id, "api")
    assert len(attempts) == 10
    assert all(a.detail.startswith(f"{CUT_OFF}the model provider did not serve") for a in attempts)
    assert {n["reason"] for n in _notices(machine)} == {NOTICE_REASON}
