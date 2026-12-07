"""The prompt the next attempt gets for a failed check, made by the real feedback and prompt code."""

import importlib.util
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock

from relay_controller import feedback
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState, FailureCategory
from relay_domain.tasks import AttemptRecord, CheckRecord

AGENT_MAIN = Path(__file__).parents[3] / "worker" / "src" / "relay_worker" / "agent_main.py"
RUN = "0194f5a0-0000-7000-8000-000000000001"
AT = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)


def _prompt_function() -> Any:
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
    spec = importlib.util.spec_from_file_location("agent_main_for_prompts", AGENT_MAIN)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"claude_agent_sdk": stub}):
        spec.loader.exec_module(module)
    return module.prompt


def next_prompt(check: CheckRecord) -> str:
    """The prompt of the attempt after one that was rejected on `check`."""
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
    attempt = AttemptRecord(
        schema_version="1.0",
        run_id=RUN,
        task_id="api",
        attempt_id="api-1",
        number=1,
        input_revision="c" * 64,
        state=AttemptState.REJECTED,
        version=2,
        holder="local-worker",
        fencing_token=1,
        base_commit="d" * 40,
        result=result,
        checks=(check,),
        failure_category=FailureCategory.SEMANTIC,
        detail="failed",
        updated_at=AT,
    )
    history = feedback.history([attempt])
    text: str = _prompt_function()(
        {
            "goal": "Make it pass.",
            "brief": "A module.",
            "writable_paths": ["src/**"],
            "feedback": [entry.model_dump(mode="json") for entry in history],
        }
    )
    return text


def leaked_from(prompt: str, source: str) -> list[str]:
    """The lines of `source`, plain, as hex or with underscores for spaces, that `prompt` carries."""
    lines = {line.strip() for line in source.splitlines() if len(line.strip()) >= 8}
    return sorted(
        line
        for line in lines
        if any(form in prompt for form in (line, line.encode().hex(), line.replace(" ", "_")))
    )
