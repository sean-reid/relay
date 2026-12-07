"""The note on a passed check reaches the stored log and never the prompt of the next attempt."""

import importlib.util
import sys
import types
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from relay_controller import feedback
from relay_controller.check_result import Executed
from relay_controller.checks import run_check
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState, FailureCategory
from relay_domain.tasks import AttemptRecord, CheckRecord

AGENT_MAIN = Path(__file__).parents[1] / "src" / "relay_worker" / "agent_main.py"
LOGS = Path(__file__).parents[2] / "controller" / "tests" / "evidence_logs"
RUN = "0194f5a0-0000-7000-8000-000000000001"
AT = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)


@pytest.fixture
def agent_prompt(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, Any]], str]:
    stub = types.ModuleType("claude_agent_sdk")
    for name in (
        "AssistantMessage",
        "ClaudeAgentOptions",
        "ResultMessage",
        "StreamEvent",
        "SystemMessage",
        "TextBlock",
        "query",
    ):
        setattr(stub, name, object)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", stub)
    spec = importlib.util.spec_from_file_location("agent_main_for_evidence", AGENT_MAIN)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.prompt  # type: ignore[no-any-return]


class Replaying:
    isolated = False

    def __init__(self, status: int) -> None:
        self.status = status

    def execute(self, check: CheckDefinition, tree: Path, log: Path) -> Executed:
        name = "go_init_exit_in_the_middle" if "-v" in check.argv else "go_without_v"
        log.write_bytes((LOGS / f"{name}.log").read_bytes())
        if self.status:
            return Executed(CheckOutcome.FAILED, self.status, f"exited with status {self.status}")
        return Executed(CheckOutcome.PASSED, 0, "")


def run(tmp_path: Path, status: int) -> tuple[CheckRecord, Path]:
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": "go@1.27",
            "argv": ["go", "test", "./b", "./a", "./c"],
            "timeout_seconds": 60,
        }
    )
    tree = tmp_path / "tree"
    tree.mkdir(parents=True)
    record = run_check(check, tree, "c" * 40, tmp_path / "run", "evidence", Replaying(status))
    assert record.output is not None
    return record, tmp_path / "run" / record.output


def attempt(number: int, check: CheckRecord) -> AttemptRecord:
    result = TaskResult(
        status=ResultStatus.CANDIDATE,
        summary="done",
        candidate_commit="b" * 40,
        artifacts=(),
        checks_claimed=(),
        uncertainties=(),
        proposed_decisions=(),
        next_context="",
    )
    return AttemptRecord(
        schema_version="1.0",
        run_id=RUN,
        task_id="api",
        attempt_id=f"api-{number}",
        number=number,
        input_revision="c" * 64,
        state=AttemptState.REJECTED,
        version=2,
        holder="local-worker",
        fencing_token=number,
        base_commit="d" * 40,
        result=result,
        checks=(check,),
        failure_category=FailureCategory.SEMANTIC,
        detail="failed",
        updated_at=AT,
    )


def test_a_note_on_an_earlier_pass_is_in_the_stored_log_and_not_in_the_next_prompt(
    tmp_path: Path, agent_prompt: Callable[[dict[str, Any]], str]
) -> None:
    passed, log = run(tmp_path / "first", 0)
    failed, _ = run(tmp_path / "second", 1)
    assert log.read_text().splitlines()[-1].startswith("relay: evidence: go test reported ok")
    history = feedback.history([attempt(1, passed), attempt(2, failed)])
    text = agent_prompt(
        {
            "goal": "Make it pass.",
            "brief": "A module.",
            "writable_paths": ["toy.go"],
            "feedback": [entry.model_dump(mode="json") for entry in history],
        }
    )
    assert "exited with status 1" in text
    for leaked in ("evidence", "PASS", "reported ok", "incomplete", "report"):
        assert leaked not in text.replace("structured result", "")
