"""The gateway as a sandbox reaches it, in each network mode, against the same requests made
from the host over plain TCP: the credential, the one-request-in-flight rule, a streamed
response and a client that hangs up mid-stream must all settle the same way."""

import json
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sandbox_fixtures import leftovers
from sandbox_fixtures import net_mode as net_mode

from relay_controller.container import DockerSandbox, bind_address
from relay_gateway.admission import AttemptBinding
from relay_gateway.fake_provider import COUNTED_TOKENS, FakeUpstream
from relay_gateway.serve import Limits, Serving, run_app, serving

pytestmark = pytest.mark.docker

MODEL = "claude-sonnet-5-5"

CLIENT = """
import http.client, json, os, sys, threading, urllib.parse

url = urllib.parse.urlsplit(os.environ["RELAY_GATEWAY_URL"])
token = os.environ.get("RELAY_ATTEMPT_TOKEN", "")
case = sys.argv[1]


def post(scenario, stream=True):
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=60)
    body = {
        "model": os.environ["MODEL"],
        "max_tokens": 100,
        "stream": stream,
        "messages": [{"role": "user", "content": "scenario:" + scenario}],
    }
    headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
    headers["authorization"] = "Bearer " + ("forged" if case == "forged" else token)
    connection.request("POST", "/v1/messages", json.dumps(body), headers)
    return connection, connection.getresponse()


def events(response, until=None):
    seen = []
    while line := response.readline():
        if line.startswith(b"event: "):
            seen.append(line[7:].strip().decode())
            if seen[-1] == until:
                break
    return seen


if case == "stream":
    connection, response = post("text")
    result = {"status": response.status, "events": events(response)}
elif case == "forged":
    connection, response = post("text")
    result = {"status": response.status}
elif case == "disconnect":
    connection, response = post("trickle")
    result = {"status": response.status, "stopped": events(response, "content_block_delta")[-1]}
    connection.sock.close()
elif case == "busy":
    first, response = post("trickle")
    result = {"first": response.status, "stopped": events(response, "content_block_delta")[-1]}
    second, other = post("text", stream=False)
    result["second"] = other.status
    other.read()
    result["rest"] = events(response)[-1]
print(json.dumps(result))
"""


class Stack:
    def __init__(self, fake: FakeUpstream, handle: Serving, sandbox: DockerSandbox) -> None:
        self.fake = fake
        self.handle = handle
        self.sandbox = sandbox
        self._serial = 0

    def attempt(self) -> tuple[AttemptBinding, str]:
        self._serial += 1
        binding = AttemptBinding(
            run_id="run-sock",
            task_id="probe",
            attempt_id=f"probe-{self._serial}",
            month=datetime.now(UTC).strftime("%Y-%m"),
            model=MODEL,
            max_output_tokens=100,
        )
        limits = Limits(attempt=10**10, task=10**10, run=10**10, month=10**10)
        return binding, self.handle.issue(binding, limits, timedelta(minutes=10))

    def over_tcp(self, case: str) -> tuple[dict[str, Any], dict[str, Any]]:
        binding, token = self.attempt()
        env = {"RELAY_GATEWAY_URL": self.handle.base_url, "RELAY_ATTEMPT_TOKEN": token}
        done = subprocess.run(
            [sys.executable, "-c", CLIENT, case],
            env={**env, "MODEL": MODEL},
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        return json.loads(done.stdout.splitlines()[-1]), self.settled(binding)

    def in_sandbox(self, case: str, tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
        binding, token = self.attempt()
        tree, out, log = tmp_path / "tree", tmp_path / "out", tmp_path / "log"
        tree.mkdir()
        out.mkdir()
        (tree / "file").write_text("x")
        status = self.sandbox.run(
            ["python", "-c", CLIENT, case],
            tree,
            env={"RELAY_ATTEMPT_TOKEN": token, "MODEL": MODEL},
            files={},
            out=out,
            gateway_port=self.handle.port,
            timeout_seconds=120,
            log=log,
        )
        assert status == 0, log.read_text()
        return json.loads(log.read_text().splitlines()[-1]), self.settled(binding)

    def settled(self, binding: AttemptBinding) -> dict[str, Any]:
        assert self.handle.drain(binding, 60)
        return self.handle.spent(binding).model_dump()


@pytest.fixture
def stack(net_mode: str, docker_image: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stack]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")

    async def count(body: Any, betas: tuple[str, ...]) -> int:
        return COUNTED_TOKENS

    fake = FakeUpstream()
    with run_app(fake.app) as port:
        base = f"http://127.0.0.1:{port}"
        with serving(host=bind_address(), api_base=base, count_tokens=count) as handle:
            yield Stack(fake, handle, DockerSandbox(docker_image))
    assert leftovers() == []


@pytest.mark.parametrize("case", ["stream", "forged", "disconnect", "busy"])
def test_a_sandbox_gets_the_answer_and_the_settlement_a_tcp_client_gets(
    stack: Stack, case: str, tmp_path: Path
) -> None:
    expected = stack.over_tcp(case)
    asked = len(stack.fake.sent())
    seen = stack.in_sandbox(case, tmp_path)
    assert seen == expected
    assert len(stack.fake.sent()) - asked == asked


def test_a_stream_through_the_sandbox_is_whole_and_charged(stack: Stack, tmp_path: Path) -> None:
    result, spent = stack.in_sandbox("stream", tmp_path)
    assert result["status"] == 200
    assert result["events"][0] == "message_start"
    assert result["events"][-1] == "message_stop"
    assert spent["requests"] == 1
    assert spent["nanos"] > 0
    assert spent["held"] == 0


def test_a_forged_credential_is_refused_through_the_sandbox(stack: Stack, tmp_path: Path) -> None:
    result, spent = stack.in_sandbox("forged", tmp_path)
    assert result == {"status": 401}
    assert spent["requests"] == 0
    assert stack.fake.sent() == []


def test_a_second_request_while_one_streams_is_refused_through_the_sandbox(
    stack: Stack, tmp_path: Path
) -> None:
    result, spent = stack.in_sandbox("busy", tmp_path)
    assert result["first"] == 200
    assert result["second"] != 200
    assert result["rest"] == "message_stop"
    assert spent["requests"] == 1


def test_a_client_that_hangs_up_mid_stream_reaches_the_provider_as_a_disconnect(
    stack: Stack, tmp_path: Path
) -> None:
    result, spent = stack.in_sandbox("disconnect", tmp_path)
    assert result["stopped"] == "content_block_delta"
    deadline = time.monotonic() + 30
    while not stack.fake.disconnects and time.monotonic() < deadline:
        time.sleep(0.1)
    assert stack.fake.disconnects == 1
    assert spent["requests"] == 1
    # Pins what the gateway does today with a disconnected stream: the reservation stays held.
    assert spent["held"] > 0
