"""relay-worker killed with SIGKILL in a real container run, then started again. The worker is a
child process started through its console script; this process holds the fake provider."""

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from journal_support import WAIT_SECONDS, Holding
from kill_support import (
    ANSWERED,
    CONSOLE_SCRIPT,
    REPORT,
    RESERVED,
    WRITE_REACH,
    child_env,
    clean_up,
    evidence_files,
    own_temp,
    quiet,
    snapshot,
    wait_until,
)
from kill_support import provider as provider
from kill_support import workers as workers
from sandbox_fixtures import leftovers
from sandbox_fixtures import net_mode as net_mode
from scripted import agent_answers

from relay_controller.dockerio import docker
from relay_controller.orphans import sweep
from relay_controller.sandbox_labels import INSTANCE, STORE, sandbox_labels
from relay_domain.states import AttemptState, RunState
from relay_store.local import LocalStore
from relay_worker.main import main
from relay_worker.recovery import RECOVERED_DETAIL

pytestmark = pytest.mark.docker


def start_worker(
    started: list[subprocess.Popen[bytes]],
    store: LocalStore,
    run_id: str,
    api_base: str,
    log: Path,
    temp: Path | None,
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
            env=child_env(temp),
        )
    started.append(process)
    return process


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
    before, temp = snapshot(), own_temp()
    try:
        child = start_worker(workers, store, run_id, api_base, tmp_path / "worker.log", temp)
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
    finally:
        fake.release.set()
        for process in workers:
            process.kill()
            process.wait(30)
        clean_up(before, temp)
    assert leftovers() == []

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
    assert leftovers() == []


def test_a_killed_run_leaves_objects_the_orphan_sweep_removes(
    net_mode: str,
    provider: tuple[Holding, str],
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
) -> None:
    fake, api_base = provider
    fake.message_at = 1
    labels = sandbox_labels(store.scratch.root)
    mine = ("--filter", f"label={STORE}={labels[STORE]}")
    run_id = submit_one()
    before, temp = snapshot(), own_temp()
    try:
        child = start_worker(workers, store, run_id, api_base, tmp_path / "worker.log", temp)
        assert fake.arrived.wait(WAIT_SECONDS * 3), "the worker never reached the provider"
        assert docker("ps", "--all", *mine, "--format", "{{.ID}}").split()
        networked = net_mode == "internal"
        if networked:
            assert docker("network", "ls", *mine, "--format", "{{.ID}}").split()
        child.kill()
        child.wait(30)
        fake.release.set()
        swept = sweep(labels[STORE], labels[INSTANCE], all_states=True)
        assert swept.containers > 0
        assert docker("ps", "--all", *mine, "--format", "{{.ID}}").split() == []
        if networked:
            assert swept.networks > 0
            assert docker("network", "ls", *mine, "--format", "{{.ID}}").split() == []
    finally:
        fake.release.set()
        for process in workers:
            process.kill()
            process.wait(30)
        clean_up(before, temp)
    assert leftovers() == []
