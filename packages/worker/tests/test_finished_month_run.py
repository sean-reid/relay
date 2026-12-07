"""A run worked by `relay-worker run` stops after a candidate kept beside the month's limit."""

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripted import REPORT, ScriptedSandbox

from bundle_fixture import file_evidence, seam
from relay_controller.checks import LOCAL
from relay_controller.environments import Sandboxes
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local import LocalStore
from relay_worker import run as run_module
from relay_worker.run import work_run


def refused(sandbox: ScriptedSandbox) -> None:
    call = sandbox.calls[-1]
    response = httpx.post(
        f"http://127.0.0.1:{call['gateway_port']}/v1/messages",
        json={
            "model": "claude-sonnet-5-5",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers={
            "Authorization": f"Bearer {call['env']['RELAY_ATTEMPT_TOKEN']}",
            "anthropic-version": "2023-06-01",
        },
        timeout=30,
    )
    assert response.status_code == 402, response.text


def test_work_run_stops_after_a_kept_candidate_beside_the_months_limit_and_says_so(
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    upstream: tuple[Any, str],
) -> None:
    box: list[ScriptedSandbox] = []

    def behave(tree: Path, out: Path) -> int | None:
        refused(box[0])
        (tree / "src/api.txt").write_text("reach\n")
        (out / "session.json").write_text(json.dumps({"turns": 1, "subtype": "success"}))
        (out / "result.json").write_text(json.dumps(REPORT))
        return 0

    sandbox = ScriptedSandbox(behave)
    box.append(sandbox)
    monkeypatch.setattr(run_module, "available", lambda: True)
    monkeypatch.setattr(run_module, "bind_address", lambda: "127.0.0.1")
    monkeypatch.setattr(run_module, "make_sandboxes", lambda: Sandboxes(sandbox))
    monkeypatch.setattr(run_module, "ContainerRunner", lambda sandboxes: LOCAL)
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    run_id = submit_one()
    said: list[str] = []
    record = work_run(
        *seam(store),
        run_id,
        evidence=file_evidence(store),
        month_limit_usd=Decimal("0.000001"),
        api_base=upstream[1],
        warn=said.append,
    )
    assert record.state is RunState.PUBLISHING
    (task,) = store.tasks(run_id)
    assert task.state is TaskState.ACCEPTED
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.state is AttemptState.ACCEPTED
    (line,) = [s for s in said if s.startswith("the limit for ")]
    assert "nothing new starts" in line
