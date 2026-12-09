"""The model's shell, in the real sandbox image under the real hardening, cannot get the attempt's
gateway token by any route, and so cannot send a request the gateway records as the attempt's
last. The real CLI runs the real agent_main against the real gateway and a scripted provider."""

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sandbox_fixtures import net_mode as net_mode
from scripted import agent_answers

from relay_controller.container import DockerSandbox
from relay_controller.worker import Assignment
from relay_domain.results import ResultStatus
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.runtime import ANSWERED
from relay_gateway.serve import Serving
from relay_worker import SdkWorker
from relay_worker.sandbox import TOKEN_FILE

pytestmark = pytest.mark.docker

PROBE = Path(__file__).parent / "support/probe_token.py"
ASKED = "scenario:overloaded sent-from-the-shell"
REPORT = {
    "status": "candidate",
    "summary": "Added the reach notes.",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}


class Spy:
    """The attempt's token as the worker handed it to the sandbox, and what the gateway's
    record of the attempt's latest answer said when the CLI's next request arrived."""

    def __init__(self) -> None:
        self.token = ""
        self.scope = ""
        self.outcome: str | None = None


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Spy:
    seen = Spy()
    real = DockerSandbox.run

    def run(self: DockerSandbox, *args: Any, **kwargs: Any) -> int | None:
        seen.token = (kwargs["out"] / TOKEN_FILE).read_text()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(DockerSandbox, "run", run)
    return seen


@pytest.fixture
def probing(
    upstream: tuple[FakeUpstream, str], gateway: Serving, spy: Spy
) -> Iterator[FakeUpstream]:
    fake, _ = upstream
    fake.requests.clear()
    command = f"python - <<'PROBE'\n{PROBE.read_text()}\nPROBE"
    inner = agent_answers(command, REPORT)

    def respond(body: dict[str, Any]) -> list[dict[str, Any]] | None:
        if body["messages"][0]["content"] == ASKED:
            return None
        turns = sum(message["role"] == "assistant" for message in body["messages"])
        if turns == 1:
            spy.outcome = gateway.gateway.last_outcomes.get(spy.scope)
        answer: list[dict[str, Any]] = inner(body)
        return answer

    fake.responder = respond
    yield fake
    fake.responder = None


def test_the_models_shell_cannot_get_the_attempt_token(
    probing: FakeUpstream,
    spy: Spy,
    make_worker: Callable[..., SdkWorker],
    docker_image: str,
    assignment: Assignment,
    net_mode: str,
) -> None:
    assignment = replace(assignment, attempt_id=f"api-token-{net_mode}")
    spy.scope = f"attempt:{assignment.run_id}/{assignment.task.id}/{assignment.attempt_id}"
    result = make_worker(DockerSandbox(docker_image)).work(assignment)

    found = json.loads((assignment.tree / "probe.json").read_text())
    reached = {channel for channel, tokens in found["channels"].items() if spy.token in tokens}
    from_the_shell = [
        request for request in probing.sent() if request["body"]["messages"][0]["content"] == ASKED
    ]
    assert found["control"] == {"environ": True, "mem": True, "ptrace": True}, found["yama"]
    assert (
        sorted(reached),
        found["attached"],
        found["sent"],
        len(from_the_shell),
        spy.outcome,
    ) == (
        [],
        [],
        None,
        0,
        ANSWERED,
    )
    assert result.status is ResultStatus.CANDIDATE
    assert len(probing.sent()) == 2
