"""relay-worker killed with SIGKILL in a real container run, then started again. The worker is a
child process started through its console script; this process holds the fake provider."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from journal_support import KEY, WAIT_SECONDS, Holding
from sandbox_fixtures import net_mode as net_mode
from scripted import agent_answers

from relay_controller.dockerio import docker
from relay_domain.states import AttemptState, RunState
from relay_gateway.serve import run_app
from relay_store.local import LocalStore
from relay_worker.main import main
from relay_worker.recovery import RECOVERED_DETAIL
from relay_worker.request_journal import SUFFIX

pytestmark = pytest.mark.docker

REPORT = {
    "status": "candidate",
    "summary": "Described reach.",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}
WRITE_REACH = "printf 'reach lists every state reachable from start\\n' > src/api.txt"
# One request of the fake provider: 16 input tokens at 2.00 USD per million, 4508 cache-write
# tokens at 2.50, 42 output tokens at 10.00.
ANSWERED = 11_722_000
# 4524 counted prompt tokens at 2.50 per million plus 1000 output tokens at 10.00.
RESERVED = 21_310_000
SANDBOX = ("--filter", "label=relay.sandbox=1")
CONSOLE_SCRIPT = Path(sys.executable).parent / "relay-worker"


def sandboxes() -> set[str]:
    containers = docker("ps", "--all", "--quiet", *SANDBOX).split()
    networks = docker("network", "ls", "--quiet", *SANDBOX).split()
    return {*containers, *networks}


def remove(names: set[str]) -> None:
    for name in names:
        if docker("ps", "--all", "--quiet", "--filter", f"id={name}"):
            docker("rm", "--force", "--volumes", name, check=False)
        else:
            docker("network", "rm", name, check=False)


@pytest.fixture
def provider(
    docker_image: str, net_mode: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Holding, str]]:
    assert docker("ps", "--all", "--quiet", "--filter", "name=relay-") == "", (
        "relay containers exist"
    )
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", KEY)
    fake = Holding()
    fake.script = agent_answers(WRITE_REACH, REPORT)
    before = sandboxes()
    try:
        with run_app(fake.app) as port:
            yield fake, f"http://127.0.0.1:{port}"
    finally:
        fake.release.set()
        remove(sandboxes() - before)


@pytest.fixture
def workers() -> Iterator[list[subprocess.Popen[bytes]]]:
    started: list[subprocess.Popen[bytes]] = []
    yield started
    for process in started:
        process.kill()
        process.wait(30)


def start_worker(
    started: list[subprocess.Popen[bytes]], store: LocalStore, run_id: str, api_base: str, log: Path
) -> subprocess.Popen[bytes]:
    with log.open("wb") as sink:
        process = subprocess.Popen(
            [
                str(CONSOLE_SCRIPT),
                "run",
                run_id,
                "--store",
                str(store.root),
                "--month-limit-usd",
                "50",
                "--max-output-tokens",
                "1000",
                "--provider-base",
                api_base,
            ],
            stdout=sink,
            stderr=subprocess.STDOUT,
            env=os.environ.copy(),
        )
    started.append(process)
    return process


def evidence_files(store: LocalStore, run_id: str) -> list[dict[str, Any]]:
    directory = store.scratch.run_directory(run_id) / "evidence"
    return [json.loads(path.read_text()) for path in sorted(directory.rglob("*.json"))]


def settled_lines(store: LocalStore, run_id: str) -> int:
    directory = store.scratch.run_directory(run_id) / "evidence"
    return sum(
        path.read_bytes().count(b'"event":"settled"') for path in directory.rglob(f"*{SUFFIX}")
    )


def wait_until(condition: Callable[[], object], what: str) -> None:
    deadline = time.monotonic() + WAIT_SECONDS * 3
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.1)


CASES = [
    # hold, the command the agent runs, messages the provider saw, answered, held, requests
    pytest.param({"count_at": 1}, WRITE_REACH, 0, 0, 0, 0, id="the first request blocks"),
    pytest.param({"message_at": 1}, WRITE_REACH, 1, 0, 1, 1, id="a request is in flight"),
    pytest.param({"message_at": 2}, WRITE_REACH, 2, 1, 1, 2, id="a second follows one settled"),
    pytest.param({}, "sleep 3600", 1, 1, 0, 1, id="all settled while the tool sleeps"),
]


@pytest.mark.parametrize(("hold", "command", "reached", "answered", "held", "requests"), CASES)
def test_a_killed_worker_is_recovered_when_started_again_and_the_run_goes_on(
    hold: dict[str, int],
    command: str,
    reached: int,
    answered: int,
    held: int,
    requests: int,
    provider: tuple[Holding, str],
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
) -> None:
    fake, api_base = provider
    fake.script = agent_answers(command, REPORT)
    fake.count_at, fake.message_at = hold.get("count_at"), hold.get("message_at")
    run_id = submit_one()
    before = sandboxes()
    child = start_worker(workers, store, run_id, api_base, tmp_path / "worker.log")
    if hold:
        assert fake.arrived.wait(WAIT_SECONDS * 3), "the worker never reached the provider"
    else:
        wait_until(lambda: settled_lines(store, run_id) >= 1, "the first request to settle")
    child.kill()
    child.wait(30)
    assert child.returncode == -9
    fake.release.set()
    assert len(fake.sent()) == reached
    (killed,) = evidence_files(store, run_id)
    assert (killed["outcome"], killed["held_nanos"]) == ("crashed", 10**9)
    assert killed["attempt_id"] == "api-1"
    remove(sandboxes() - before)

    fake.release.clear()
    fake.script = agent_answers(WRITE_REACH, REPORT)
    fake.count_at = fake.message_at = None
    argv = ["run", run_id, "--store", str(store.root), "--month-limit-usd", "50"]
    assert main([*argv, "--max-output-tokens", "1000", "--provider-base", api_base]) == 0

    assert store.run(run_id).state is RunState.PUBLISHING
    first, *later = sorted(evidence_files(store, run_id), key=lambda item: item["number"])
    assert first["attempt_id"] == "api-1"
    assert first["detail"] == RECOVERED_DETAIL
    assert (first["ledger_nanos"], first["held_nanos"]) == (answered * ANSWERED, held * RESERVED)
    assert (first["requests"], first["drained"]) == (requests, held == 0)
    assert later
    assert all(item["refusal_reason"] is None for item in later)
    *_, last = store.attempts(run_id, "api")
    assert last.state is AttemptState.ACCEPTED
    assert len(fake.sent()) > reached
