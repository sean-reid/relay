"""The real agent_main.py, the Agent SDK and its CLI, the real gateway and a scripted provider
review a candidate's diff and answer with a verdict, on a model other than the attempt's, inside
the task's own budget.

Needs the optional dependency group: uv run --group agent pytest packages/worker
"""

import importlib
import importlib.util
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from local_sandbox import LocalSandbox
from scripted import agent_answers, evidence_of

from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Assignment
from relay_domain.money import to_nanos
from relay_domain.review import ReviewFinding, ReviewVerdict
from relay_domain.routes import TOP_CODE
from relay_gateway.admission import task_scope
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.serve import Serving
from relay_worker import SdkWorker

if os.environ.get("RELAY_REQUIRE_AGENT") == "1":
    importlib.import_module("claude_agent_sdk")
else:
    pytest.importorskip("claude_agent_sdk")

REVIEWING = "Another attempt produced the diff below"
DIFF = "Files changed: src/api.txt\n\nDiff:\n+reach(start) lists every state reachable from start\n"
REJECT = {
    "verdict": "reject",
    "findings": [
        {"file": "src/api.txt", "line": 1, "problem": "The note does not say what reach returns."}
    ],
}


def first_message(body: dict[str, Any]) -> str:
    return json.dumps(body["messages"][0])


def reviewing(assignment: Assignment) -> Assignment:
    return replace(
        assignment,
        route_policy=TOP_CODE,
        attempt_id=f"{assignment.attempt_id}-review",
        number=2,
        feedback=(),
        showing=DIFF,
    )


def answering(verdict: dict[str, Any]) -> Callable[[FakeUpstream], None]:
    def install(fake: FakeUpstream) -> None:
        fake.requests.clear()
        fake.responder = agent_answers("ls && grep -c reach src/api.txt", verdict)

    return install


@pytest.fixture
def provider(upstream: tuple[FakeUpstream, str]) -> Iterator[FakeUpstream]:
    fake, _ = upstream
    yield fake
    fake.responder = None


def test_the_reviewer_reads_the_diff_on_the_review_model_and_its_verdict_comes_back_whole(
    provider: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    gateway: Serving,
    tmp_path: Path,
) -> None:
    answering(REJECT)(provider)
    given = reviewing(assignment)
    verdict = make_worker(LocalSandbox()).review(given)

    assert verdict == ReviewVerdict(
        verdict="reject",
        findings=(
            ReviewFinding(
                file="src/api.txt", line=1, problem="The note does not say what reach returns."
            ),
        ),
    )
    body = provider.sent()[0]["body"]
    assert body["model"] == "claude-opus-5-5"
    names = {tool["name"] for tool in body["tools"]}
    assert not {"Write", "Edit"} & names
    first = first_message(body)
    assert REVIEWING in first
    assert "+reach(start) lists every state reachable from start" in first
    assert "Add the reach function to the API notes." in first
    (shown,) = [t for t in body["tools"] if "StructuredOutput" in t["name"]]
    assert set(shown["input_schema"]["properties"]) == {"verdict", "findings"}

    spent = evidence_of(tmp_path, given)
    assert spent["outcome"] == "reviewed"
    assert spent["ledger_nanos"] > 0
    allowance = gateway.ledger.allowance(task_scope(given.run_id, given.task.id))
    assert allowance.limit == to_nanos(given.task.model_budget_usd)
    assert allowance.settled == spent["ledger_nanos"]


def test_an_answer_that_is_not_a_verdict_ends_the_review_with_an_error_and_no_verdict(
    provider: FakeUpstream,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
) -> None:
    answering({"verdict": "reject", "findings": []})(provider)
    with pytest.raises(WorkerCrashError, match="verdict is invalid"):
        make_worker(LocalSandbox()).review(reviewing(assignment))
