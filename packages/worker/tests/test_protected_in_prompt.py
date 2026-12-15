"""Through the controller and the agent: the paths the checks protect reach the agent's prompt."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_prompt_support import agent_prompt as agent_prompt
from loop_harness import NOVEMBER, Machine
from loop_harness import machine as machine
from slice_support import init_repo, submit_local_slice

PROTECTED = ["**/conftest.py", "pyproject.toml", "docs/**"]


def test_the_agent_is_told_the_protected_paths_a_path_it_may_write_can_match(
    machine: Machine, tmp_path: Path, agent_prompt: Callable[[dict[str, Any]], str]
) -> None:
    def only_the_first(run: dict[str, Any]) -> None:
        run["project_id"] = "loop-protected"
        run["tasks"] = run["tasks"][:1]

    def protecting(checks: dict[str, Any]) -> None:
        checks["checks"] = checks["checks"][:1]
        checks["checks"][0]["protected_paths"] = PROTECTED

    repo = init_repo(tmp_path / "project")
    submit_local_slice(repo, machine.store, only_the_first, protecting, NOVEMBER)
    machine.run()
    assigned = json.loads(machine.sandbox.calls[-1]["files"]["assignment.json"])
    assert assigned["writable_paths"] == ["src/**"]
    assert assigned["protected_paths"] == ["**/conftest.py"]
    text = agent_prompt(assigned)
    assert "You may change only files matching: src/**." in text
    assert (
        "These paths are protected by the checks, so an attempt that adds or changes one is "
        "refused: **/conftest.py."
    ) in text
