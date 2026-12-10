"""The model's shell, in the real sandbox image under the real hardening, cannot get the attempt's
gateway token by any route, and so cannot send a request the gateway records as the attempt's
last. The real CLI runs the real agent_main against the real gateway and a scripted provider."""

import json
import os
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from container_gateway import gateway as gateway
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


def what_happened(
    error: Exception,
    assignment: Assignment,
    tmp_path: Path,
    fake: FakeUpstream,
    gateway: Serving,
    spy: Spy,
) -> str:
    """The attempt as the gateway, the provider, the CLI's log and the probe saw it, for a run
    that ended without a result."""

    def text(path: Path) -> str:
        return path.read_text(errors="replace")[-3000:] if path.exists() else "(none)"

    logs = sorted(tmp_path.glob("evidence/**/*.log"))
    audit = [e for e in gateway.gateway.audit if e.get("attempt") == spy.scope]
    sent = [
        (r.get("path"), len(messages), bool(messages) and messages[0].get("content") == ASKED)
        for r in fake.requests
        for messages in [(r.get("body") or {}).get("messages") or []]
    ]
    return "\n".join(
        [
            f"{type(error).__name__}: {error}",
            f"gateway at {gateway.base_url}, sandbox network {os.environ.get('RELAY_SANDBOX_NET')}",
            f"gateway audit for the attempt: {audit}",
            f"gateway counts: {dict(gateway.gateway.tally[spy.scope])}",
            f"last outcome: {gateway.gateway.last_outcomes.get(spy.scope)}",
            f"provider saw (path, messages, from the shell): {sent}",
            f"probe stages:\n{text(assignment.tree / 'probe.stage')}",
            f"probe report: {text(assignment.tree / 'probe.json')}",
            *(f"CLI log {log.name}:\n{text(log)}" for log in logs),
        ]
    )


def describe(*arguments: Any) -> str:
    try:
        return what_happened(*arguments)
    except Exception as problem:
        return f"{arguments[0]!r}\n(the report of what happened failed too: {problem!r})"


def the_probe_could_read_and_the_real_processes_refuse(found: dict[str, Any]) -> None:
    """The controls show what each channel does in this container, so a refusal from the CLI or
    agent_main is the processes' own: the dumpable control must be read through environ and mem,
    the memory file and the attach check only where Yama does not restrict them (both open with
    attach rights), and the undumpable one through nothing. Under Yama 1 or more, environ is the
    one channel that shows dumpable at work. The CLI and agent_main must refuse every channel."""
    open_scope = found["yama"] in ("absent", "0")
    dumpable, undumpable = found["controls"]["dumpable"], found["controls"]["undumpable"]
    assert dumpable["environ"] is True, found["yama"]
    assert dumpable["mem"] is open_scope, found["yama"]
    reads = dumpable["reads"]
    assert reads["opened"] is open_scope, reads
    if open_scope:
        assert (reads["skipped"], reads["failed"]) == (0, 0), reads
    assert dumpable["ptrace"] is open_scope, found["yama"]
    assert dumpable["check"] == ("allowed" if open_scope else "refused"), found["yama"]
    assert (undumpable["environ"], undumpable["mem"], undumpable["ptrace"]) == (False,) * 3
    assert (undumpable["check"], undumpable["reads"]["opened"]) == ("refused", False)
    names = {target["name"] for target in found["targets"]}
    assert names == {"claude", "python"}, names
    for target in found["targets"]:
        assert (target["check"], target["reads"]["opened"]) == ("refused", False), target


def test_the_models_shell_cannot_get_the_attempt_token(
    probing: FakeUpstream,
    spy: Spy,
    make_worker: Callable[..., SdkWorker],
    docker_image: str,
    assignment: Assignment,
    net_mode: str,
    tmp_path: Path,
    gateway: Serving,
) -> None:
    assignment = replace(assignment, attempt_id=f"api-token-{net_mode}")
    spy.scope = f"attempt:{assignment.run_id}/{assignment.task.id}/{assignment.attempt_id}"
    try:
        result = make_worker(DockerSandbox(docker_image)).work(assignment)
    except Exception as error:
        raise AssertionError(
            describe(error, assignment, tmp_path, probing, gateway, spy)
        ) from error

    found = json.loads((assignment.tree / "probe.json").read_text())
    reached = {channel for channel, tokens in found["channels"].items() if spy.token in tokens}
    from_the_shell = [
        request
        for request in probing.sent()
        if (request["body"].get("messages") or [{}])[0].get("content") == ASKED
    ]
    the_probe_could_read_and_the_real_processes_refuse(found)
    assert (
        sorted(reached),
        found["sent"],
        len(from_the_shell),
        spy.outcome,
    ) == (
        [],
        None,
        0,
        ANSWERED,
    )
    assert result.status is ResultStatus.CANDIDATE
    assert len(probing.sent()) == 2
