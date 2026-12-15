import importlib.util
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

AGENT_MAIN = Path(__file__).parents[2] / "src" / "relay_worker" / "agent_main.py"


@pytest.fixture
def agent_prompt(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, Any]], str]:
    """`prompt` from the real agent_main.py, with a stand-in for the SDK it imports."""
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
    spec = importlib.util.spec_from_file_location("agent_main_under_test", AGENT_MAIN)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.prompt  # type: ignore[no-any-return]
