"""The command a status line tells the owner to run next."""

import pytest

from relay_domain import installed
from relay_domain.states import RunState
from relay_store.report import _next_step

NAMED = {
    RunState.QUEUED: "run",
    RunState.RUNNING: "run",
    RunState.PUBLISHING: "publish",
    RunState.PAUSED: "resume",
    RunState.NEEDS_INPUT: "questions",
    RunState.FAILED: "report",
}


@pytest.mark.parametrize("wheel", [False, True])
@pytest.mark.parametrize(("state", "command"), NAMED.items())
def test_the_next_step_is_spelled_for_this_relay(
    monkeypatch: pytest.MonkeyPatch, wheel: bool, state: RunState, command: str
) -> None:
    monkeypatch.setattr(installed, "from_wheel", lambda: wheel)
    said = _next_step({"run": {"state": state.value, "run_id": "r1"}}, True, None)
    assert f"relay {command} r1" in said
    assert ("uv run" in said) is not wheel
