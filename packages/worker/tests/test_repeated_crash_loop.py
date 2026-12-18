"""Through the real worker and the controller loop: a crash the same request repeats ends the task,
and the failures of the provider are waited out."""

import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from loop_harness import Machine, ask
from loop_harness import machine as machine
from loop_harness import submit as submit
from scripted import ScriptedSandbox

from relay_controller.crashes import CUT_OFF, REFUSED
from relay_controller.enduring import NOTICE_REASON, REPEATED_REASON
from relay_controller.notices import NOTICES
from relay_domain.states import AttemptState, TaskState
from relay_gateway import provider_relay


def _session(
    status: int | None, errors: list[str], reply_error: str | None = None
) -> Callable[[Path, Path], int | None]:
    def behave(tree: Path, out: Path) -> int | None:
        session = {"subtype": "success", "is_error": True, "errors": errors, "turns": 1}
        found = session | {"api_error_status": status, "reply_error": reply_error}
        (out / "session.json").write_text(json.dumps(found))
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
        "the same failure ended the last 2 attempts; the report has it. The failure: "
        "no route for policy standard-code@1; the known ones are"
    )
    (notice,) = _notices(machine)
    assert (notice["task_id"], notice["reason"], notice["count"]) == ("api", REPEATED_REASON, 2)
    assert {a.state for a in machine.store.attempts(run_id, "api")} == {AttemptState.CRASHED}
    _cycle(machine, routes={})
    assert len(_notices(machine)) == 1


def _gateway_then(
    machine: Machine,
    steps: list[tuple[tuple[Any, ...] | None, int]],
    session: dict[str, Any],
    status: int | None = 1,
) -> ScriptedSandbox:
    """A sandbox that asks the real gateway once for each step, with the provider failing as the
    step says (None for answering), and then ends as the real CLI does with `session`."""

    def behave(tree: Path, out: Path) -> int | None:
        call = machine.sandbox.calls[-1]
        assigned = json.loads(call["files"]["assignment.json"])
        base = f"http://127.0.0.1:{call['gateway_port']}"
        token = call["token"]
        for failing, _ in steps:
            machine.fake.failing = failing
            ask(base, token, 1000, assigned["model"])
        machine.fake.failing = None
        (out / "session.json").write_text(json.dumps({"subtype": "success", "turns": 1} | session))
        return status

    return ScriptedSandbox(behave)


ENDED = {"is_error": True, "errors": ["ResultError: the agent returned an error result"]}
AWAY_OR_REFUSED = [
    (429, "rate_limit_error"),
    (500, "api_error"),
    (529, "overloaded_error"),
]


@pytest.mark.parametrize(("status", "kind"), AWAY_OR_REFUSED)
def test_ten_attempts_whose_last_answer_was_a_provider_fault_do_not_fail_the_task(
    machine: Machine,
    submit: Callable[..., str],
    status: int,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provider_relay, "TOTAL_WAIT", 0)
    run_id = submit("one")
    machine.sandbox = _gateway_then(
        machine, [((status, kind), 1)], ENDED | {"api_error_status": status}
    )
    for _ in range(10):
        _cycle(machine)
        assert _task(machine, run_id).state is TaskState.READY
    attempts = machine.store.attempts(run_id, "api")
    assert len(attempts) == 10
    assert all(a.detail.startswith(f"{CUT_OFF}the model provider did not serve") for a in attempts)
    assert {n["reason"] for n in _notices(machine)} == {NOTICE_REASON}


def test_a_key_only_the_messages_endpoint_refuses_fails_the_task_with_one_notice(
    machine: Machine, submit: Callable[..., str]
) -> None:
    status = 401
    run_id = submit("one")
    machine.sandbox = _gateway_then(
        machine, [((status, "authentication_error"), 1)], ENDED | {"api_error_status": status}
    )
    for _ in range(2):
        _cycle(machine)
    task = _task(machine, run_id)
    assert task.state is TaskState.FAILED
    assert task.blocker is not None
    assert "the model provider refused the attempt's key" in task.blocker
    assert [n["reason"] for n in _notices(machine)] == [REPEATED_REASON]
    attempts = machine.store.attempts(run_id, "api")
    assert all(a.detail.startswith(REFUSED) for a in attempts)


def test_a_403_for_the_attempts_model_fails_the_task_with_the_model_and_the_providers_words(
    machine: Machine, submit: Callable[..., str]
) -> None:
    said = "Your API key does not have permission to use the specified resource."
    run_id = submit("one")
    machine.fake.denied = {"claude-sonnet-5-5": said}
    machine.sandbox = _gateway_then(machine, [(None, 1)], ENDED | {"api_error_status": 403})
    for _ in range(2):
        _cycle(machine)
    task = _task(machine, run_id)
    assert task.state is TaskState.FAILED
    assert task.blocker is not None
    assert f"the provider denied the key access to claude-sonnet-5-5: {said}" in task.blocker
    assert "refused the attempt's key" not in task.blocker
    assert [n["reason"] for n in _notices(machine)] == [REPEATED_REASON]


def test_a_fault_then_an_answer_then_the_attempts_own_failure_stays_bounded(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    machine.sandbox = _gateway_then(
        machine, [((529, "overloaded_error"), 1), (None, 1)], ENDED | {"api_error_status": 400}
    )
    for _ in range(2):
        _cycle(machine)
    task = _task(machine, run_id)
    assert task.state is TaskState.FAILED
    assert [n["reason"] for n in _notices(machine)] == [REPEATED_REASON]
    assert not any(a.detail.startswith(CUT_OFF) for a in machine.store.attempts(run_id, "api"))


def test_a_status_the_cli_reports_with_no_fault_in_the_gateways_record_is_bounded(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    machine.sandbox = ScriptedSandbox(_session(500, ["ResultError: Internal error"]))
    for _ in range(2):
        _cycle(machine)
    assert _task(machine, run_id).state is TaskState.FAILED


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
        "the same failure ended the last 2 attempts; the report has it. The failure: "
        "the agent exited with status 1: prompt is too long"
    )
    assert [n["reason"] for n in _notices(machine)] == [REPEATED_REASON]


BALANCE = (
    400,
    "invalid_request_error",
    "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing.",
)


def test_a_provider_that_answers_the_balance_is_too_low_is_waited_out(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    machine.sandbox = _gateway_then(
        machine, [(BALANCE, 1)], ENDED | {"errors": ["ResultError: Credit balance is too low"]}
    )
    for _ in range(10):
        _cycle(machine)
        assert _task(machine, run_id).state is TaskState.READY
    attempts = machine.store.attempts(run_id, "api")
    assert all(a.detail.startswith(f"{CUT_OFF}the provider's balance is too low") for a in attempts)
    assert {n["reason"] for n in _notices(machine)} == {NOTICE_REASON}


@pytest.mark.parametrize("requests", [0, 1])
def test_a_session_that_claims_a_billing_error_the_gateway_never_saw_is_bounded(
    machine: Machine, submit: Callable[..., str], requests: int
) -> None:
    run_id = submit("one")
    forged = ENDED | {"api_error_status": 400, "reply_error": "billing_error"}
    machine.sandbox = _gateway_then(machine, [(None, 1)] * requests, forged)
    for _ in range(2):
        _cycle(machine)
    task = _task(machine, run_id)
    assert task.state is TaskState.FAILED
    assert [n["reason"] for n in _notices(machine)] == [REPEATED_REASON]
    assert not any(a.detail.startswith(CUT_OFF) for a in machine.store.attempts(run_id, "api"))


def test_a_balance_that_the_provider_restored_before_the_failure_is_bounded(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    machine.sandbox = _gateway_then(
        machine, [(BALANCE, 1), (None, 1)], ENDED | {"api_error_status": 400}
    )
    for _ in range(2):
        _cycle(machine)
    assert _task(machine, run_id).state is TaskState.FAILED


def test_an_attempt_the_provider_answered_that_ran_past_its_time_limit_is_a_counted_failure(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    machine.sandbox = _gateway_then(machine, [(None, 1)], {}, status=None)
    for _ in range(2):
        _cycle(machine)
    attempts = machine.store.attempts(run_id, "api")
    assert [a.state for a in attempts] == [AttemptState.REJECTED, AttemptState.REJECTED]
    assert "ran past its time limit of" in attempts[0].detail
    task = _task(machine, run_id)
    assert (task.state, task.semantic_attempts, task.infrastructure_retries) == (
        TaskState.FAILED,
        2,
        0,
    )


def test_an_attempt_that_made_no_request_and_ran_past_its_time_limit_is_a_bounded_crash(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    machine.sandbox = ScriptedSandbox(lambda tree, out: None)
    for _ in range(2):
        _cycle(machine)
    attempts = machine.store.attempts(run_id, "api")
    assert {a.state for a in attempts} == {AttemptState.CRASHED}
    assert all("was killed after" in a.detail for a in attempts)
    assert not any(a.detail.startswith(CUT_OFF) for a in attempts)
    assert _task(machine, run_id).state is TaskState.FAILED


def test_an_attempt_that_ran_past_its_time_limit_while_the_provider_was_away_is_waited_out(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    steps: list[tuple[tuple[Any, ...] | None, int]] = [((529, "overloaded_error"), 1)]
    machine.sandbox = _gateway_then(machine, steps, {}, status=None)
    for _ in range(5):
        _cycle(machine)
        assert _task(machine, run_id).state is TaskState.READY
    assert all(a.detail.startswith(CUT_OFF) for a in machine.store.attempts(run_id, "api"))
