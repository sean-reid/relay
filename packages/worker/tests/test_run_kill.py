"""relay-worker killed with SIGKILL in a real container run, then started again. The worker is a
child process started through its console script; this process holds the fake provider."""

import json
import os
import re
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
from relay_worker.sdk_worker import AGENT_MAIN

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
CONSOLE_SCRIPT = Path(sys.executable).parent / "relay-worker"


def remove() -> None:
    """Remove the sandboxes a killed worker of this checkout left, until a few quiet seconds show
    it is creating no more. Only a run container that mounts this checkout's agent script, the
    forwarder on its network, and that network are touched; another run's sandboxes are not."""
    quiet = 0
    while quiet < 3:
        removed = False
        for name in docker(
            "ps", "--all", "--filter", "label=relay.sandbox=1", "--format", "{{.Names}}"
        ).split():
            if not name.startswith("relay-run-"):
                continue
            inspected = docker(
                "inspect",
                "--format",
                "{{json .Mounts}} {{json .NetworkSettings.Networks}}",
                name,
                check=False,
            )
            if str(AGENT_MAIN) not in inspected:
                continue
            for network in re.findall(r"relay-net-([0-9a-f]+)", inspected):
                docker("rm", "--force", "--volumes", f"relay-fwd-{network}", check=False)
                docker("rm", "--force", "--volumes", name, check=False)
                docker("network", "rm", f"relay-net-{network}", check=False)
            docker("rm", "--force", "--volumes", name, check=False)
            removed = True
        quiet = 0 if removed else quiet + 1
        time.sleep(1)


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
    try:
        with run_app(fake.app) as port:
            yield fake, f"http://127.0.0.1:{port}"
    finally:
        fake.release.set()
        remove()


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


def sent_lines(store: LocalStore, run_id: str) -> int:
    directory = store.scratch.run_directory(run_id) / "evidence"
    return sum(path.read_bytes().count(b'"event":"sent"') for path in directory.rglob(f"*{SUFFIX}"))


def quiet(store: LocalStore, run_id: str, seconds: float = 4) -> bool:
    """Whether the journal has a settled request for every sent one, and has not changed lately."""
    settled = settled_lines(store, run_id)
    if settled == 0 or settled != sent_lines(store, run_id):
        return False
    time.sleep(seconds)
    return settled == settled_lines(store, run_id) == sent_lines(store, run_id)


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
    pytest.param(
        {},
        "python3 -c 'import time; time.sleep(3600)'",
        None,
        None,
        0,
        None,
        id="all settled while the tool sleeps",
    ),
]


@pytest.mark.parametrize(("hold", "command", "reached", "answered", "held", "requests"), CASES)
def test_a_killed_worker_is_recovered_when_started_again_and_the_run_goes_on(
    hold: dict[str, int],
    command: str,
    reached: int | None,
    answered: int | None,
    held: int,
    requests: int | None,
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
    child = start_worker(workers, store, run_id, api_base, tmp_path / "worker.log")
    if hold:
        assert fake.arrived.wait(WAIT_SECONDS * 3), "the worker never reached the provider"
    else:
        wait_until(lambda: quiet(store, run_id), "every request to settle")
    child.kill()
    child.wait(30)
    assert child.returncode == -9
    fake.release.set()
    if reached is None:
        reached = answered = requests = len(fake.sent())
    assert len(fake.sent()) == reached
    assert answered is not None
    assert requests is not None
    (killed,) = evidence_files(store, run_id)
    assert (killed["outcome"], killed["held_nanos"]) == ("crashed", 10**9)
    assert killed["attempt_id"] == "api-1"
    remove()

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
