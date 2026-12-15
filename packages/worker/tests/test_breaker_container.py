"""The breaker in the real container, behind the real gateway and the scripted provider: what it
does to its tree stays in the container's copy, and its break is run again in a container."""

import json
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any

import pytest
from sandbox_fixtures import leftovers, named_leftovers
from sandbox_fixtures import net_mode as net_mode
from scripted import agent_answers
from slice_support import show

from bundle_fixture import file_evidence, seam
from relay_controller.container import DockerSandbox
from relay_domain.states import RunState
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.serve import run_app
from relay_store.local import LocalStore
from relay_worker.run import work_run

pytestmark = pytest.mark.docker

BREAKING = "Try to break the accepted result"
WRITE_REACH = "printf 'reach lists every state reachable from start\\n' > src/api.txt"
REACH_OUT = "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), 3)\""
RUINS = "printf ruined > src/api.txt; touch src/new.txt; ls src"
REPORT = {
    "status": "candidate",
    "summary": "Described reach.",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}
FOUND = {
    "probes": [
        {
            "command": "grep -q nothing-of-the-kind src/api.txt || { echo 'sink state missing'; exit 1; }",
            "exit_status": 1,
            "expected_line": "sink state missing",
            "finding": "broke",
            "detail": "The notes never name the sink.",
        },
        {
            "command": REACH_OUT,
            "exit_status": 1,
            "expected_line": "Traceback (most recent call last):",
            "finding": "broke",
            "detail": "It reaches an outside host.",
        },
        {
            "command": "test ! -e src/new.txt",
            "exit_status": 0,
            "finding": "broke",
            "detail": "A file appears in src.",
        },
    ]
}


def answer(body: dict[str, Any]) -> Any:
    if BREAKING in json.dumps(body["messages"][0]):
        return agent_answers(RUINS, FOUND)(body)
    return agent_answers(WRITE_REACH, REPORT)(body)


@pytest.fixture
def provider(
    docker_image: str, net_mode: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[FakeUpstream, str]]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    fake = FakeUpstream()
    fake.responder = answer
    with run_app(fake.app) as port:
        yield fake, f"http://127.0.0.1:{port}"
    assert [*leftovers(), *named_leftovers()] == []


def breaking(run: dict[str, Any]) -> None:
    run["schema_version"] = "1.4"
    run["budget"]["breaker_model_usd"] = "0.40"


def test_what_the_breaker_does_in_its_container_never_reaches_the_accepted_result(
    provider: tuple[FakeUpstream, str],
    store: LocalStore,
    submit_one: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, api_base = provider
    sessions: list[dict[str, Any]] = []
    real = DockerSandbox.run

    def watching(self: DockerSandbox, *args: Any, **kwargs: Any) -> int | None:
        sessions.append(json.loads(kwargs["files"]["assignment.json"].read_text()))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(DockerSandbox, "run", watching)
    run_id = submit_one(manifest=breaking)
    record = work_run(
        *seam(store),
        run_id,
        evidence=file_evidence(store),
        month_limit_usd=Decimal("50.00"),
        api_base=api_base,
    )
    assert record.state is RunState.PUBLISHING

    assert [(item["task_id"], item["breaking"]) for item in sessions] == [
        ("api", False),
        ("breaker", True),
    ]
    assert len(fake.sent()) == 4

    candidate = store.candidate(run_id)
    assert candidate is not None
    assert show(store, run_id, f"{candidate.head}:src/api.txt") == (
        "reach lists every state reachable from start\n"
    )
    listing = show(store, run_id, f"{candidate.head}:src")
    assert "api.txt" in listing
    assert "new.txt" not in listing

    found = store.breaker(run_id)
    assert found is not None
    assert (found.ended, found.candidate) == ("finished", candidate.head)
    assert [(p.command, p.reproduced) for p in found.probes] == [
        ("grep -q nothing-of-the-kind src/api.txt || { echo 'sink state missing'; exit 1; }", True),
        (REACH_OUT, True),
        ("test ! -e src/new.txt", False),
    ]
