"""The real agent_main.py, the real Agent SDK and its CLI, the real gateway, a scripted provider.

Needs the optional dependency group: uv run --group agent pytest packages/worker
"""

import asyncio
import importlib
import importlib.util
import json
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from local_sandbox import LocalSandbox
from scripted import agent_answers, evidence_of

from relay_controller.scripted import OutageError
from relay_controller.worker import Assignment
from relay_domain.catalog import load_catalog
from relay_domain.cost import settled_nanos
from relay_domain.results import ResultStatus
from relay_domain.usage import normalize
from relay_gateway import fake_provider
from relay_gateway.fake_provider import USAGE, FakeUpstream
from relay_gateway.serve import Serving
from relay_worker import DEFAULT_ROUTES, SdkWorker
from relay_worker.agent_files import MAX_SESSION_TEXT, _session
from relay_worker.no_result import SMALLER_STEPS, ended_without_result
from relay_worker.sdk_worker import AGENT_MAIN

if os.environ.get("RELAY_REQUIRE_AGENT") == "1":
    importlib.import_module("claude_agent_sdk")
else:
    pytest.importorskip("claude_agent_sdk")

REPORT = {
    "status": "candidate",
    "summary": "Added the reach notes.",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}


@pytest.fixture
def scripted(upstream: tuple[FakeUpstream, str]) -> Iterator[FakeUpstream]:
    fake, _ = upstream
    fake.requests.clear()
    fake.responder = agent_answers("printf 'reach: three places\\n' > src/reach.txt", REPORT)
    yield fake
    fake.responder = None


def test_a_real_session_edits_the_tree_reports_and_is_metered(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    gateway: Serving,
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    assignment = replace(assignment, attempt_id="api-complete")
    sandbox = LocalSandbox()
    result = make_worker(sandbox).work(assignment)

    assert result.status is ResultStatus.CANDIDATE
    assert result.summary == REPORT["summary"]
    shown = subprocess.run(
        ["git", "-C", str(assignment.tree), "show", "--name-only", "--format=", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert shown == ["src/reach.txt"]
    assert (assignment.tree / "src/reach.txt").read_text() == "reach: three places\n"

    (call,) = sandbox.calls
    environment = json.dumps(call["env"])
    assert "RELAY_PROVIDER_API_KEY" not in environment
    assert "sk-ant-provider-secret-for-tests" not in environment

    sent = scripted.sent()
    assert len(sent) == 2
    for request in sent:
        body = request["body"]
        assert body["model"] == "claude-sonnet-5-5"
        assert body["max_tokens"] == DEFAULT_ROUTES["standard-code@1"].max_output_tokens
        assert body["output_config"]["effort"] == "medium"
        assert request["headers"]["x-api-key"] == "sk-ant-provider-secret-for-tests"
        assert not any(name == "Agent" for name in (t["name"] for t in body["tools"]))
        assert {t["name"] for t in body["tools"]} <= {
            "Read",
            "Write",
            "Edit",
            "Glob",
            "Grep",
            "Bash",
            "StructuredOutput",
            "DeferredToolPlaceholder",
        }
        text = json.dumps(body["messages"]) + json.dumps(body["system"])
        assert "Co-Authored-By" not in text
        assert "Generated with" not in text

    evidence = evidence_of(tmp_path, assignment)
    each = settled_nanos(normalize(USAGE), load_catalog().price("claude-sonnet-5-5"))
    assert evidence["outcome"] == "candidate"
    assert (evidence["requests"], evidence["refused"], evidence["unresolved"]) == (2, 0, 0)
    assert evidence["drained"] is True
    assert evidence["ledger_nanos"] == 2 * each
    assert evidence["input_tokens"] == 2 * normalize(USAGE).prompt_tokens
    assert evidence["output_tokens"] == 2 * USAGE["output_tokens"]
    assert evidence["turns"] >= 2
    assert evidence["sdk_cost_usd"] is not None
    allowance = gateway.ledger.allowance(
        f"attempt:run-0001/{assignment.task.id}/{assignment.attempt_id}"
    )
    assert (allowance.reserved, allowance.settled) == (0, 2 * each)


@pytest.mark.parametrize(
    ("policy", "model"),
    [("standard-code@2", "claude-sonnet-5-6"), ("top-code@2", "claude-opus-5-6")],
)
def test_a_session_on_a_newer_policy_asks_for_its_model_and_is_priced_at_it(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
    policy: str,
    model: str,
) -> None:
    assignment = replace(assignment, attempt_id=f"api-{model}", route_policy=policy)
    result = make_worker(LocalSandbox()).work(assignment)

    assert result.status is ResultStatus.CANDIDATE
    for request in scripted.sent():
        assert request["body"]["model"] == model
        assert request["body"]["output_config"]["effort"] == DEFAULT_ROUTES[policy].effort
        assert request["body"]["thinking"]["type"] == "adaptive"
    evidence = evidence_of(tmp_path, assignment)
    each = settled_nanos(normalize(USAGE), load_catalog().price(model))
    assert (evidence["refused"], evidence["ledger_nanos"]) == (0, 2 * each)


def test_a_session_that_ends_blocked_hands_back_its_question_and_the_prompt_carried_the_rules(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
) -> None:
    ask = {
        "kind": "conflict",
        "text": "The check wants A and the brief wants B. Under A I add a flag.",
        "choices": ["A", "B"],
    }
    blocked = REPORT | {"status": "blocked", "summary": "The check contradicts the brief."}
    scripted.responder = agent_answers("true", blocked | {"questions": [ask]})
    assignment = replace(assignment, attempt_id="api-asks")
    result = make_worker(LocalSandbox()).work(assignment)

    assert (result.status, result.candidate_commit) == (ResultStatus.BLOCKED, None)
    assert [(q.kind.value, q.text, q.choices) for q in result.questions] == [
        ("conflict", ask["text"], ("A", "B"))
    ]
    first = json.dumps(scripted.sent()[0]["body"]["messages"])
    assert "failed these checks" in first
    assert "Never pick a side in a conflict between a check and the brief" in first


def test_a_session_with_no_structured_answer_is_a_failed_attempt(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    scripted.responder = lambda body: [{"type": "text", "text": "All done."}]
    assignment = replace(assignment, attempt_id="api-silent")
    route = DEFAULT_ROUTES["standard-code@1"].model_copy(update={"max_turns": 3})
    worker = make_worker(LocalSandbox(), routes={assignment.task.route_policy: route})
    result = worker.work(assignment)
    assert result.status is ResultStatus.FAILED
    assert result.summary.startswith("the session ended after 2 turns with no result")
    assert len(scripted.sent()) == 2
    evidence = evidence_of(tmp_path, assignment)
    assert evidence["outcome"] == "failed"
    assert evidence["session_text"] == "All done.\n\nAll done."
    assert (evidence["responses"], evidence["output_limit_responses"]) == (2, 0)


def test_responses_that_stop_at_the_output_limit_are_counted(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = fake_provider._sse

    def limited(event: str, data: dict[str, Any]) -> bytes:
        if event == "message_start":
            data = {"message": data["message"] | {"stop_reason": None}}
        if event == "message_delta" and cut[0]:
            data = {**data, "delta": {**data["delta"], "stop_reason": "max_tokens"}}
        return real(event, data)

    cut = [False]

    def answer(body: dict[str, Any]) -> list[dict[str, Any]]:
        turns = sum(message["role"] == "assistant" for message in body["messages"])
        cut[0] = turns < 2
        return [{"type": "text", "text": "Half a thought" if cut[0] else "Done."}]

    monkeypatch.setattr(fake_provider, "_sse", limited)
    scripted.responder = answer
    assignment = replace(assignment, attempt_id="api-limited")
    route = DEFAULT_ROUTES["standard-code@1"].model_copy(update={"max_turns": 3})
    worker = make_worker(LocalSandbox(), routes={assignment.task.route_policy: route})
    result = worker.work(assignment)
    assert result.summary == (
        "the session ended after 4 turns with no result; "
        "2 of 4 responses stopped at the output limit"
    )
    assert len(scripted.sent()) == 4
    evidence = evidence_of(tmp_path, assignment)
    assert (evidence["responses"], evidence["output_limit_responses"]) == (4, 2)


def _agent_main() -> Any:
    spec = importlib.util.spec_from_file_location("agent_main_with_sdk", AGENT_MAIN)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_agent_counts_responses_that_stopped_at_the_output_limit_and_keeps_the_tail() -> None:
    import claude_agent_sdk as sdk

    transcript = _agent_main().Transcript()

    def event(kind: str, **fields: Any) -> Any:
        return sdk.StreamEvent(uuid="u", session_id="s", event={"type": kind, **fields})

    def ends(stop: str) -> Any:
        return event("message_delta", delta={"stop_reason": stop})

    for stop in ("max_tokens", "end_turn", "max_tokens"):
        transcript.stream(event("message_start"))
        transcript.stream(ends(stop))
    transcript.stream(event("message_start"))
    side = sdk.StreamEvent(
        uuid="u", session_id="s", event={"type": "message_start"}, parent_tool_use_id="t"
    )
    transcript.stream(side)
    for text in ("a" * 9000, "second", "third"):
        block = sdk.TextBlock(text=text)
        transcript.add(sdk.AssistantMessage(content=[block], model="m"))
    facts = transcript.facts()
    assert (facts["responses"], facts["output_limit_responses"]) == (4, 2)
    assert len(facts["text"]) == MAX_SESSION_TEXT
    assert facts["text"].endswith("second\n\nthird")


def _finished_then(error: Exception | None, structured: Any) -> Callable[..., Any]:
    import claude_agent_sdk as sdk

    async def query(**_: Any) -> Any:
        yield sdk.ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=2,
            session_id="s",
            structured_output=structured,
            errors=[],
        )
        if error is not None:
            raise error

    return query


def _run_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, query: Callable[..., Any]
) -> tuple[int, dict[str, Any]]:
    module = _agent_main()
    monkeypatch.setattr(module, "query", query)
    monkeypatch.setattr(module, "prompt", lambda assignment: "")
    monkeypatch.setattr(module, "options", lambda assignment, env: None)
    status = asyncio.run(module.session({}, tmp_path, {}))
    return status, json.loads((tmp_path / "session.json").read_text())


def test_an_error_raised_after_the_final_message_is_kept_in_the_session_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    query = _finished_then(RuntimeError("the CLI exited with code 1"), None)
    status, written = _run_session(monkeypatch, tmp_path, query)
    assert status == 1
    assert written["errors"] == ["RuntimeError: the CLI exited with code 1"]
    assert ended_without_result(status, _session(tmp_path)) is False


def test_a_finished_session_with_no_error_is_recorded_clean(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    status, written = _run_session(monkeypatch, tmp_path, _finished_then(None, None))
    assert (status, written["errors"]) == (1, [])
    assert ended_without_result(status, _session(tmp_path)) is True


def test_a_result_that_cannot_be_written_is_a_crash_not_the_models_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "result.json").mkdir()
    status, written = _run_session(monkeypatch, tmp_path, _finished_then(None, {"status": "x"}))
    assert status == 1
    assert "result.json was not written" in written["errors"][0]
    assert ended_without_result(status, _session(tmp_path)) is False


def test_a_session_whose_every_reply_is_cut_is_a_failed_attempt_not_a_crash(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = fake_provider._sse

    def limited(event: str, data: dict[str, Any]) -> bytes:
        if event == "message_start":
            data = {"message": data["message"] | {"stop_reason": None}}
        if event == "message_delta":
            data = {**data, "delta": {**data["delta"], "stop_reason": "max_tokens"}}
        return real(event, data)

    monkeypatch.setattr(fake_provider, "_sse", limited)
    scripted.responder = lambda body: [{"type": "text", "text": "Half a thought"}]
    assignment = replace(assignment, attempt_id="api-cut")
    result = make_worker(LocalSandbox()).work(assignment)
    assert result.status is ResultStatus.FAILED
    assert result.summary == (
        "a single reply was longer than the 32000 token output limit, "
        "so the session ended after 4 turns with no result"
    )
    assert result.next_context == SMALLER_STEPS
    evidence = evidence_of(tmp_path, assignment)
    assert (evidence["outcome"], evidence["exit_status"]) == ("failed", 1)
    assert (evidence["responses"], evidence["output_limit_responses"]) == (4, 4)
    assert evidence["requests"] == 4
    assert evidence["ledger_nanos"] > 0


def test_a_balance_the_provider_says_is_too_low_is_an_outage_the_run_waits_out(
    scripted: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
) -> None:
    scripted.failing = (
        400,
        "invalid_request_error",
        "Your credit balance is too low to access the API. Please go to Plans & Billing to "
        "upgrade or purchase credits.",
    )
    assignment = replace(assignment, attempt_id="api-balance")
    try:
        with pytest.raises(OutageError, match="balance is too low"):
            make_worker(LocalSandbox()).work(assignment)
    finally:
        scripted.failing = None
