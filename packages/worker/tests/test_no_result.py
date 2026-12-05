"""A session that ends with no structured result is the model's failed attempt, not a crash."""

import asyncio
import importlib.util
import json
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from scripted import ScriptedSandbox, evidence_of

from relay_controller.questions import classified
from relay_controller.scripted import OutageError, WorkerCrashError
from relay_controller.worker import Assignment
from relay_domain.results import ResultStatus
from relay_worker import SdkWorker
from relay_worker.agent_files import MAX_SESSION_TEXT, _session
from relay_worker.models import SessionFile
from relay_worker.no_result import (
    NEXT_TIME,
    SMALLER_STEPS,
    cut_at_output_limit,
    ended_without_result,
    over_the_limit,
    reason,
)
from relay_worker.sdk_worker import AGENT_MAIN

FINISHED: dict[str, Any] = {
    "subtype": "success",
    "is_error": False,
    "stop_reason": "stop_sequence",
    "turns": 5,
    "errors": [],
    "api_error_status": None,
    "responses": 5,
    "output_limit_responses": 4,
    "text": "I wrote the proof in notes.md",
}


def _session_of(**changes: Any) -> SessionFile:
    return SessionFile.model_validate(FINISHED | changes)


@pytest.mark.parametrize(
    ("status", "changes", "verdict"),
    [
        (1, {}, True),
        (1, {"subtype": "error_max_turns", "is_error": True, "errors": ["max turns"]}, True),
        (1, {"subtype": "error_max_structured_output_retries", "is_error": True}, True),
        (None, {}, False),
        (0, {}, False),
        (137, {}, False),
        (3, {}, False),
        (1, {"is_error": True, "errors": []}, False),
        (1, {"is_error": None}, False),
        (1, {"api_error_status": 529}, False),
        (1, {"subtype": "error_max_turns", "api_error_status": 500}, False),
        (1, {"errors": ["credit balance too low"]}, False),
        (1, {"subtype": "error_during_execution", "is_error": True}, False),
        (1, {"subtype": "error_max_budget_usd", "is_error": True}, False),
        (1, {"subtype": None, "errors": ["ProcessError: exit 1"]}, False),
    ],
)
def test_which_endings_are_the_models_and_which_are_crashes(
    status: int | None, changes: dict[str, Any], verdict: bool
) -> None:
    assert ended_without_result(status, _session_of(**changes)) is verdict


def test_a_process_with_no_session_record_is_a_crash() -> None:
    assert ended_without_result(1, None) is False


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        (
            {},
            "the session ended after 5 turns with no result; "
            "4 of 5 responses stopped at the output limit",
        ),
        ({"output_limit_responses": 0}, "the session ended after 5 turns with no result"),
        (
            {"responses": None, "output_limit_responses": None},
            "the session ended after 5 turns with no result",
        ),
        (
            {"turns": 1, "output_limit_responses": 0},
            "the session ended after 1 turn with no result",
        ),
        ({"turns": None, "output_limit_responses": 0}, "the session ended with no result"),
        (
            {"subtype": "error_max_turns", "output_limit_responses": 0},
            "the session reached its turn limit after 5 turns with no result",
        ),
        (
            {"subtype": "error_max_structured_output_retries", "output_limit_responses": 0},
            "the session could not give a valid result after 5 turns",
        ),
    ],
)
def test_the_reason_says_what_the_record_holds_and_no_more(
    changes: dict[str, Any], said: str
) -> None:
    assert reason(_session_of(**changes)) == said


def _ends(
    session: dict[str, Any] | None, status: int | None = 1
) -> Callable[[Path, Path], int | None]:
    def behave(tree: Path, out: Path) -> int | None:
        if session is not None:
            (out / "session.json").write_text(json.dumps(session))
        return status

    return behave


def test_a_session_with_no_result_is_a_failed_attempt_with_its_reason_and_text(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    result = make_worker(ScriptedSandbox(_ends(FINISHED))).work(assignment)
    assert result.status is ResultStatus.FAILED
    assert result.summary == (
        "the session ended after 5 turns with no result; "
        "4 of 5 responses stopped at the output limit"
    )
    assert result.next_context == NEXT_TIME
    assert result.candidate_commit is None
    assert not classified(result).asks
    evidence = evidence_of(tmp_path, assignment)
    assert evidence["outcome"] == "failed"
    assert evidence["detail"] == result.summary
    assert evidence["session_text"] == FINISHED["text"]
    assert (evidence["session_subtype"], evidence["stop_reason"]) == ("success", "stop_sequence")
    assert (evidence["responses"], evidence["output_limit_responses"]) == (5, 4)


def test_the_kept_text_is_its_last_characters_without_control_characters(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    text = "start" + "x" * 30_000 + "‮\x07line one\n\tline two"
    make_worker(ScriptedSandbox(_ends(FINISHED | {"text": text}))).work(assignment)
    kept = evidence_of(tmp_path, assignment)["session_text"]
    assert len(kept) <= MAX_SESSION_TEXT
    assert kept.endswith("line one\n\tline two")
    assert "‮" not in kept
    assert "\x07" not in kept
    assert not kept.startswith("start")


def test_exit_one_with_a_result_file_present_is_a_crash(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    def behave(tree: Path, out: Path) -> int | None:
        (out / "session.json").write_text(json.dumps(FINISHED))
        (out / "result.json").write_text("{}")
        return 1

    with pytest.raises(WorkerCrashError, match="status 1"):
        make_worker(ScriptedSandbox(behave)).work(assignment)
    assert evidence_of(tmp_path, assignment)["outcome"] == "crashed"


@pytest.mark.parametrize(
    ("session", "status", "message"),
    [
        (None, 1, "status 1"),
        (None, None, "killed after"),
        ({"errors": ["ProcessError: the CLI exited"]}, 1, "status 1: ProcessError"),
        (FINISHED | {"is_error": True, "api_error_status": 529}, 1, "status 1"),
        (FINISHED, 137, "status 137"),
    ],
)
def test_a_real_crash_stays_a_crash(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
    session: dict[str, Any] | None,
    status: int | None,
    message: str,
) -> None:
    with pytest.raises(WorkerCrashError, match=message):
        make_worker(ScriptedSandbox(_ends(session, status))).work(assignment)
    assert evidence_of(tmp_path, assignment)["outcome"] == "crashed"


@pytest.mark.parametrize(
    ("session", "status", "outage"),
    [
        (FINISHED | {"is_error": True, "api_error_status": 429}, 1, True),
        (FINISHED | {"is_error": True, "api_error_status": 500}, 1, True),
        (FINISHED | {"is_error": True, "api_error_status": 529}, 1, True),
        (FINISHED | {"is_error": True, "api_error_status": 400}, 1, False),
        (FINISHED | {"is_error": True, "api_error_status": 404}, 1, False),
        (FINISHED | {"is_error": True, "errors": ["ProcessError: exit 1"]}, 1, False),
        (None, 1, False),
        (None, None, True),
    ],
)
def test_a_crash_is_an_outage_only_when_the_provider_or_a_timeout_caused_it(
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    session: dict[str, Any] | None,
    status: int | None,
    outage: bool,
) -> None:
    with pytest.raises(WorkerCrashError) as raised:
        make_worker(ScriptedSandbox(_ends(session, status))).work(assignment)
    assert isinstance(raised.value, OutageError) is outage


class _Stand:
    """A stand-in for an SDK message: whatever it is given, and None for the rest."""

    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)

    def __getattr__(self, name: str) -> Any:
        return None


def _stand_in_sdk() -> types.ModuleType:
    sdk = types.ModuleType("claude_agent_sdk")
    for name in ("AssistantMessage", "ResultMessage", "StreamEvent", "SystemMessage", "TextBlock"):
        setattr(sdk, name, type(name, (_Stand,), {}))
    for name in ("ClaudeAgentOptions", "query"):
        setattr(sdk, name, object)
    return sdk


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """The real agent_main.py under a stand-in for the SDK it imports."""
    sdk = _stand_in_sdk()
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)
    spec = importlib.util.spec_from_file_location("agent_main_stand_in", AGENT_MAIN)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "prompt", lambda assignment: "")
    monkeypatch.setattr(module, "options", lambda assignment, env: None)
    return module


def _finished_then(agent: types.ModuleType, error: Exception | None, structured: Any) -> None:
    sdk = sys.modules["claude_agent_sdk"]

    async def query(**_: Any) -> Any:
        yield sdk.ResultMessage(
            subtype="success",
            is_error=False,
            num_turns=2,
            structured_output=structured,
            errors=[],
        )
        if error is not None:
            raise error

    agent.__dict__["query"] = query


def _run_session(agent: types.ModuleType, out: Path) -> tuple[int, dict[str, Any]]:
    status = asyncio.run(agent.session({}, out, {}))
    return status, json.loads((out / "session.json").read_text())


def test_an_error_raised_after_the_final_message_is_kept_in_the_session_record(
    agent: types.ModuleType, tmp_path: Path
) -> None:
    _finished_then(agent, RuntimeError("the CLI exited with code 1"), None)
    status, written = _run_session(agent, tmp_path)
    assert status == 1
    assert written["errors"] == ["RuntimeError: the CLI exited with code 1"]
    assert ended_without_result(status, _session(tmp_path)) is False


def test_a_finished_session_with_no_error_is_recorded_clean(
    agent: types.ModuleType, tmp_path: Path
) -> None:
    _finished_then(agent, None, None)
    status, written = _run_session(agent, tmp_path)
    assert (status, written["errors"]) == (1, [])
    assert ended_without_result(status, _session(tmp_path)) is True


def test_a_structured_result_is_written_and_exits_zero(
    agent: types.ModuleType, tmp_path: Path
) -> None:
    _finished_then(agent, None, {"status": "failed"})
    status, _ = _run_session(agent, tmp_path)
    assert status == 0
    assert json.loads((tmp_path / "result.json").read_text()) == {"status": "failed"}


def test_a_result_that_cannot_be_written_is_a_crash_with_the_error_recorded(
    agent: types.ModuleType, tmp_path: Path
) -> None:
    (tmp_path / "result.json").mkdir()
    _finished_then(agent, None, {"status": "failed"})
    status, written = _run_session(agent, tmp_path)
    assert status == 1
    assert "result.json was not written" in written["errors"][0]
    assert ended_without_result(status, _session(tmp_path)) is False


def test_the_agent_counts_stream_endings_and_keeps_the_tail_of_what_was_said(
    agent: types.ModuleType,
) -> None:
    sdk = sys.modules["claude_agent_sdk"]
    transcript = agent.Transcript()
    for stop in ("max_tokens", "end_turn", "max_tokens"):
        transcript.stream(sdk.StreamEvent(event={"type": "message_start"}))
        transcript.stream(
            sdk.StreamEvent(event={"type": "message_delta", "delta": {"stop_reason": stop}})
        )
    transcript.stream(sdk.StreamEvent(event={"type": "message_start"}))
    transcript.stream(sdk.StreamEvent(event={"type": "message_start"}, parent_tool_use_id="t"))
    for text in ("a" * 9000, "second", "third"):
        transcript.add(sdk.AssistantMessage(content=[sdk.TextBlock(text=text)]))
    facts = transcript.facts()
    assert (facts["responses"], facts["output_limit_responses"]) == (4, 2)
    assert len(facts["text"]) == MAX_SESSION_TEXT
    assert facts["text"].endswith("second\n\nthird")


CUT: dict[str, Any] = FINISHED | {
    "subtype": "success",
    "is_error": True,
    "errors": ["the reply was cut off"],
    "output_limit_error": True,
}


@pytest.mark.parametrize(
    ("status", "changes", "verdict"),
    [
        (1, {}, True),
        (2, {}, True),
        (1, {"api_error_status": 400}, True),
        (1, {"output_limit_error": False}, False),
        (1, {"output_limit_error": None}, False),
        (0, {}, False),
        (None, {}, False),
    ],
)
def test_only_a_session_whose_last_reply_was_cut_ended_at_the_output_limit(
    status: int | None, changes: dict[str, Any], verdict: bool
) -> None:
    assert cut_at_output_limit(status, SessionFile.model_validate(CUT | changes)) is verdict


def test_no_session_record_is_never_the_output_limit() -> None:
    assert cut_at_output_limit(1, None) is False


def test_a_cut_reply_is_a_failed_attempt_that_says_how_long_it_may_be_and_what_to_change(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    result = make_worker(ScriptedSandbox(_ends(CUT))).work(assignment)
    assert result.status is ResultStatus.FAILED
    assert result.candidate_commit is None
    assert result.summary == (
        "a single reply was longer than the 16000 token output limit, "
        "so the session ended after 5 turns with no result"
    )
    assert result.next_context == SMALLER_STEPS
    assert not classified(result).asks
    evidence = evidence_of(tmp_path, assignment)
    assert (evidence["outcome"], evidence["detail"]) == ("failed", result.summary)
    assert evidence["output_limit_responses"] == 4


def test_a_cut_reply_names_no_provider_or_product() -> None:
    said = over_the_limit(SessionFile.model_validate(CUT), 16_000)
    text = f"{said.summary} {said.next_context}".lower()
    assert not {"claude", "anthropic", "sonnet", "haiku", "opus"} & set(text.split())


def test_a_result_file_beside_a_cut_reply_is_the_result(
    make_worker: Callable[..., SdkWorker], assignment: Assignment, tmp_path: Path
) -> None:
    def behave(tree: Path, out: Path) -> int | None:
        (out / "session.json").write_text(json.dumps(CUT))
        (out / "result.json").write_text("{}")
        return 1

    with pytest.raises(WorkerCrashError, match="status 1"):
        make_worker(ScriptedSandbox(behave)).work(assignment)


def _replies(agent: types.ModuleType, *errors: str | None) -> Any:
    sdk = sys.modules["claude_agent_sdk"]
    transcript = agent.Transcript()
    for error in errors:
        transcript.add(sdk.AssistantMessage(content=[], error=error))
    return transcript


def test_the_agent_records_that_its_last_reply_was_cut_at_the_output_maximum(
    agent: types.ModuleType,
) -> None:
    assert _replies(agent, None, "max_output_tokens").facts()["output_limit_error"] is True


def test_a_reply_after_a_cut_one_means_the_session_went_on(agent: types.ModuleType) -> None:
    assert _replies(agent, "max_output_tokens", None).facts()["output_limit_error"] is False


def test_other_reply_errors_are_not_the_output_limit(agent: types.ModuleType) -> None:
    assert _replies(agent, "rate_limit").facts()["output_limit_error"] is False


def test_a_cut_reply_in_a_subagent_is_not_the_sessions(agent: types.ModuleType) -> None:
    sdk = sys.modules["claude_agent_sdk"]
    transcript = _replies(agent, None)
    transcript.add(
        sdk.AssistantMessage(content=[], error="max_output_tokens", parent_tool_use_id="t")
    )
    assert transcript.facts()["output_limit_error"] is False


def test_an_error_raised_with_a_cut_reply_still_records_the_cut(
    agent: types.ModuleType, tmp_path: Path
) -> None:
    sdk = sys.modules["claude_agent_sdk"]

    async def query(**_: Any) -> Any:
        yield sdk.AssistantMessage(content=[], error="max_output_tokens")
        raise RuntimeError("the CLI exited with code 1")

    agent.__dict__["query"] = query
    status, written = _run_session(agent, tmp_path)
    assert status == 1
    assert written["output_limit_error"] is True
    assert cut_at_output_limit(status, _session(tmp_path)) is True
