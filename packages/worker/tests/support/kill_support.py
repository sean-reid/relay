"""What a test needs to start relay-worker as a child process against a held fake provider, kill
it, and remove exactly the containers, networks and directories it left."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from journal_support import KEY, WAIT_SECONDS, Holding
from sandbox_fixtures import (
    OWN,
    SOCKET_LIMIT,
    named_leftovers,
    session_env,
    session_temp,
    socket_directories,
)
from scripted import agent_answers

from relay_controller.dockerio import docker
from relay_gateway.serve import run_app
from relay_store.local import LocalStore
from relay_worker.request_journal import SUFFIX

REPORT = {
    "status": "candidate",
    "summary": "Described reach.",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}
WRITE_REACH = "printf 'reach lists every state reachable from start\\n' > src/api.txt"
SLEEP = "python3 -c 'import time; time.sleep(3600)'"
# One request of the fake provider: 16 input tokens at 2.00 USD per million, 4508 cache-write
# tokens at 2.50, 42 output tokens at 10.00.
ANSWERED = 11_722_000
# 4524 counted prompt tokens at 2.50 per million plus 1000 output tokens at 10.00.
RESERVED = 21_310_000
CONSOLE_SCRIPT = Path(sys.executable).parent / "relay-worker"


def sandbox_objects() -> tuple[set[str], set[str]]:
    """The ids of every container and network of this session's sandboxes."""
    containers = docker("ps", "--all", "--quiet", *OWN).split()
    networks = docker("network", "ls", "--quiet", *OWN).split()
    return set(containers), set(networks)


def relay_directories() -> set[Path]:
    return socket_directories()


def own_temp() -> Path | None:
    """A temporary directory for the worker alone inside the session's, or None when a unix socket
    under it would pass the path length limit, in which case the worker uses the session's."""
    parent = session_temp()
    if parent is None:
        return None
    directory = Path(tempfile.mkdtemp(prefix="w-", dir=parent))
    if len(str(directory)) + len("/relay-sock-xxxxxxxx/gateway.sock") < SOCKET_LIMIT:
        return directory
    directory.rmdir()
    return None


def clean_up(before: tuple[set[str], set[str], set[Path]], temp: Path | None) -> None:
    """Remove what a killed worker left: every labelled container and network that is new since
    `before` (containers first, then networks), until a few quiet seconds show it is creating no
    more, then its directories: its own temporary directory, or with the system one, the
    `relay-sock-*` directories that are new since `before`."""
    quiet = 0
    while quiet < 3:
        containers, networks = sandbox_objects()
        new_containers, new_networks = containers - before[0], networks - before[1]
        for name in new_containers:
            docker("rm", "--force", "--volumes", name, check=False)
        for name in new_networks:
            docker("network", "rm", name, check=False)
        quiet = 0 if new_containers or new_networks else quiet + 1
        time.sleep(1)
    for path in [temp] if temp else relay_directories() - before[2]:
        shutil.rmtree(path, ignore_errors=True)


def snapshot() -> tuple[set[str], set[str], set[Path]]:
    containers, networks = sandbox_objects()
    return containers, networks, relay_directories()


@pytest.fixture
def provider(
    docker_image: str, net_mode: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Holding, str]]:
    assert named_leftovers() == [], "sandbox containers exist"
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", KEY)
    fake = Holding()
    fake.script = agent_answers(WRITE_REACH, REPORT)
    try:
        with run_app(fake.app) as port:
            yield fake, f"http://127.0.0.1:{port}"
    finally:
        fake.release.set()


@pytest.fixture
def workers() -> Iterator[list[subprocess.Popen[bytes]]]:
    started: list[subprocess.Popen[bytes]] = []
    yield started
    for process in started:
        process.kill()
        process.wait(30)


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


def wait_until(condition: Callable[[], object], what: str, seconds: float | None = None) -> None:
    deadline = time.monotonic() + (WAIT_SECONDS * 3 if seconds is None else seconds)
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.1)


def child_env(temp: Path | None) -> dict[str, str]:
    return {**os.environ, **session_env(), **({"TMPDIR": str(temp)} if temp else {})}
