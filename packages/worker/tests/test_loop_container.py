"""relay-worker loop as a child process over real containers and the real gateway, against a fake
provider this process holds. Each test removes exactly what it created, by snapshot."""

import os
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from journal_support import WAIT_SECONDS, Holding
from kill_support import (
    ANSWERED,
    CONSOLE_SCRIPT,
    REPORT,
    RESERVED,
    SLEEP,
    WRITE_REACH,
    child_env,
    clean_up,
    evidence_files,
    own_temp,
    quiet,
    relay_directories,
    sandbox_objects,
    snapshot,
    wait_until,
)
from kill_support import provider as provider
from kill_support import workers as workers
from sandbox_fixtures import OWN_LABEL, leftovers
from sandbox_fixtures import net_mode as net_mode
from scripted import agent_answers
from stop_support import remember, stacks_env, wait_for_exit

from relay_controller.dockerio import docker
from relay_controller.sandbox_labels import SANDBOX, STORE
from relay_domain.states import AttemptState, RunState
from relay_store.local import LocalStore
from relay_worker.recovery import RECOVERED_DETAIL

pytestmark = pytest.mark.docker

STOP_SECONDS = 90


def start_loop(
    started: list[subprocess.Popen[bytes]],
    store: LocalStore,
    api_base: str,
    log: Path,
    temp: Path | None,
    *flags: str,
    month: str = "50",
    slots: int = 1,
) -> subprocess.Popen[bytes]:
    argv = [
        str(CONSOLE_SCRIPT),
        "loop",
        "--store",
        str(store.root),
        "--month-limit-usd",
        month,
        "--max-output-tokens",
        "1000",
        "--provider-base",
        api_base,
        "--max-concurrent",
        str(slots),
        *flags,
    ]
    with log.open("ab") as sink:
        process = subprocess.Popen(
            argv, stdout=sink, stderr=subprocess.STDOUT, env={**child_env(temp), **stacks_env(log)}
        )
    started.append(process)
    remember(process, log)
    return process


@contextmanager
def machine(
    workers: list[subprocess.Popen[bytes]],
) -> Iterator[tuple[tuple[set[str], set[str], set[Path]], Path | None]]:
    """The snapshot to clean up to and the worker's own temporary directory; whatever a failing
    test leaves is removed, and nothing stays labelled."""
    before, temp = snapshot(), own_temp()
    try:
        yield before, temp
    finally:
        for process in workers:
            process.kill()
            process.wait(30)
        clean_up(before, temp)


def state(store: LocalStore, run_id: str) -> RunState:
    return store.run(run_id).state


def two(submit_one: Callable[..., str]) -> tuple[str, str]:
    def named(name: str) -> str:
        return submit_one(manifest=lambda run: run.update(project_id=f"loop-{name}"))

    return named("one"), named("two")


def test_a_run_is_worked_to_publishing_by_one_cycle_of_the_loop(
    provider: tuple[Holding, str],
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
) -> None:
    _, api_base = provider
    run_id = submit_one()
    with machine(workers) as (before, temp):
        child = start_loop(workers, store, api_base, tmp_path / "loop.log", temp, "--once")
        assert child.wait(WAIT_SECONDS * 3) == 0, (tmp_path / "loop.log").read_text()
        assert sandbox_objects() == before[:2]
    assert leftovers() == []
    assert state(store, run_id) is RunState.PUBLISHING
    (record,) = evidence_files(store, run_id)
    assert (record["outcome"], record["refusal_reason"]) == ("candidate", None)
    assert store.attempts(run_id, "api")[-1].state is AttemptState.ACCEPTED


def test_sigterm_interrupts_the_attempt_and_a_restart_finishes_the_run_counting_the_spend_once(
    provider: tuple[Holding, str],
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
) -> None:
    fake, api_base = provider
    fake.script = agent_answers(SLEEP, REPORT)
    run_id = submit_one()
    # The second attempt makes two requests, so its last is admitted with the first attempt's
    # spend and one answered request counted; counting the first attempt twice refuses it.
    limit = "0.050615"
    with machine(workers) as (before, temp):
        child = start_loop(
            workers,
            store,
            api_base,
            tmp_path / "one.log",
            temp,
            "--interval",
            "1",
            month=limit,
            slots=2,
        )
        wait_until(lambda: quiet(store, run_id), "the agent to wait on its tool")
        child.send_signal(signal.SIGTERM)
        assert wait_for_exit(child, STOP_SECONDS) == 130
        assert sandbox_objects() == before[:2]
        (interrupted,) = evidence_files(store, run_id)
        assert interrupted["outcome"] == "interrupted"
        assert interrupted["detail"].startswith("the attempt was interrupted: SandboxError: ")
        assert interrupted["ledger_nanos"] == interrupted["requests"] * ANSWERED > 0
        assert interrupted["held_nanos"] == 0

        fake.script = agent_answers(WRITE_REACH, REPORT)
        again = start_loop(
            workers, store, api_base, tmp_path / "two.log", temp, "--interval", "1", month=limit
        )
        wait_until(lambda: state(store, run_id) is RunState.PUBLISHING, "the run to publish")
        again.send_signal(signal.SIGINT)
        assert wait_for_exit(again, STOP_SECONDS) == 0
        assert sandbox_objects() == before[:2]
    assert leftovers() == []
    first, second = sorted(evidence_files(store, run_id), key=lambda item: item["number"])
    assert (first["outcome"], second["outcome"]) == ("interrupted", "candidate")
    assert second["refusal_reason"] is None
    assert second["requests"] == 2
    before_last = first["ledger_nanos"] + (second["requests"] - 1) * ANSWERED + RESERVED
    assert before_last <= Decimal(limit) * 10**9 < before_last + first["ledger_nanos"]


def test_the_first_interrupt_lets_the_attempt_finish_and_the_loop_stops_without_the_next(
    provider: tuple[Holding, str],
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
) -> None:
    fake, api_base = provider
    fake.message_at = 1
    runs = two(submit_one)
    with machine(workers) as (before, temp):
        child = start_loop(workers, store, api_base, tmp_path / "loop.log", temp, "--interval", "1")
        assert fake.arrived.wait(WAIT_SECONDS * 3), "the loop never reached the provider"
        child.send_signal(signal.SIGINT)
        fake.release.set()
        assert child.wait(WAIT_SECONDS * 3) == 0, (tmp_path / "loop.log").read_text()
        assert sandbox_objects() == before[:2]
    assert leftovers() == []
    assert sorted(state(store, run_id).value for run_id in runs) == ["publishing", "queued"]
    (worked,) = [run_id for run_id in runs if state(store, run_id) is RunState.PUBLISHING]
    (record,) = evidence_files(store, worked)
    assert (record["outcome"], record["refusal_reason"]) == ("candidate", None)


def decoy(image: str, *labels: str) -> str:
    name = f"decoy-{uuid.uuid4().hex[:12]}"
    options = [item for label in (*labels, OWN_LABEL) for item in ("--label", label)]
    docker("create", "--name", name, *options, "--entrypoint", "sleep", image, "300")
    return name


def exists(name: str) -> bool:
    return docker("ps", "--all", "--quiet", "--filter", f"name=^{name}$").strip() != ""


def test_a_killed_loop_is_swept_recovered_and_finished_by_the_next_start_and_nothing_else_goes(
    provider: tuple[Holding, str],
    docker_image: str,
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
    net_mode: str,
) -> None:
    fake, api_base = provider
    fake.message_at = 1
    run_id = submit_one()
    decoys: list[Any] = []
    try:
        decoys.append(decoy(docker_image, f"{SANDBOX}=1", f"{STORE}={'f' * 16}"))
        decoys.append(decoy(docker_image, f"{SANDBOX}=1"))
        with machine(workers) as (before, temp):
            child = start_loop(
                workers, store, api_base, tmp_path / "one.log", temp, "--interval", "1"
            )
            assert fake.arrived.wait(WAIT_SECONDS * 3), "the loop never reached the provider"
            child.kill()
            child.wait(30)
            assert child.returncode == -9
            fake.release.set()
            containers, networks = sandbox_objects()
            dead_containers, dead_networks = containers - before[0], networks - before[1]
            assert dead_containers
            if net_mode == "internal":
                assert dead_networks
            else:
                assert not dead_networks
                folders = temp.glob("relay-sock-*") if temp else relay_directories() - before[2]
                assert list(folders)
            (killed,) = evidence_files(store, run_id)
            assert (killed["outcome"], killed["held_nanos"]) == ("crashed", 10**9)

            fake.release.clear()
            fake.message_at = None
            fake.script = agent_answers(WRITE_REACH, REPORT)
            again = start_loop(
                workers, store, api_base, tmp_path / "two.log", temp, "--interval", "1"
            )

            def swept() -> bool:
                now_containers, now_networks = sandbox_objects()
                return not (dead_containers & now_containers or dead_networks & now_networks)

            wait_until(swept, "the start to sweep the dead process's objects", WAIT_SECONDS)
            assert [exists(name) for name in decoys] == [True, True]
            wait_until(lambda: state(store, run_id) is RunState.PUBLISHING, "the run to publish")
            again.send_signal(signal.SIGINT)
            assert wait_for_exit(again, STOP_SECONDS) == 0
    finally:
        for name in decoys:
            docker("rm", "--force", "--volumes", name, check=False)
    assert leftovers() == []
    first, *later = sorted(evidence_files(store, run_id), key=lambda item: item["number"])
    assert first["detail"] == RECOVERED_DETAIL
    assert (first["ledger_nanos"], first["held_nanos"], first["requests"]) == (0, RESERVED, 1)
    assert later
    assert all(item["refusal_reason"] is None for item in later)
    assert store.attempts(run_id, "api")[-1].state is AttemptState.ACCEPTED


def docker_clients() -> set[str]:
    """The docker clients attached to sandbox containers that were started from this session's
    children, which carry the session label in their environment."""
    found = subprocess.run(
        ["pgrep", "-f", "docker start --attach relay-run-"], capture_output=True, text=True
    )
    if not found.stdout.split():
        return set()
    listing = subprocess.run(
        ["ps", "eww", "-o", "pid=,command=", "-p", ",".join(found.stdout.split())],
        capture_output=True,
        text=True,
    )
    return {
        line.split()[0]
        for line in listing.stdout.splitlines()
        if f"RELAY_TEST_LABEL={OWN_LABEL}" in line
    }


def start_in_own_group(
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    api_base: str,
    log: Path,
    temp: Path | None,
) -> subprocess.Popen[bytes]:
    """The loop as a terminal runs it: a process group of its own, which Ctrl-C signals whole."""
    argv = [
        str(CONSOLE_SCRIPT),
        "loop",
        "--store",
        str(store.root),
        "--month-limit-usd",
        "50",
        "--max-output-tokens",
        "1000",
        "--provider-base",
        api_base,
        "--interval",
        "1",
        "--max-concurrent",
        "1",
    ]
    with log.open("ab") as sink:
        process = subprocess.Popen(
            argv,
            stdout=sink,
            stderr=subprocess.STDOUT,
            env={**child_env(temp), **stacks_env(log)},
            start_new_session=True,
        )
    workers.append(process)
    remember(process, log)
    return process


def test_ctrl_c_from_a_terminal_lets_the_attempt_finish_and_applies_its_result(
    provider: tuple[Holding, str],
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
) -> None:
    fake, api_base = provider
    fake.message_at = 1
    runs = two(submit_one)
    clients = docker_clients()
    with machine(workers) as (before, temp):
        child = start_in_own_group(workers, store, api_base, tmp_path / "loop.log", temp)
        assert fake.arrived.wait(WAIT_SECONDS * 3), "the loop never reached the provider"
        os.killpg(child.pid, signal.SIGINT)
        fake.release.set()
        assert child.wait(WAIT_SECONDS * 3) == 0, (tmp_path / "loop.log").read_text()
        assert sandbox_objects() == before[:2]
    assert leftovers() == []
    assert docker_clients() == clients
    assert sorted(state(store, run_id).value for run_id in runs) == ["publishing", "queued"]
    (worked,) = [run_id for run_id in runs if state(store, run_id) is RunState.PUBLISHING]
    (record,) = evidence_files(store, worked)
    assert (record["outcome"], record["refusal_reason"]) == ("candidate", None)


def test_sigterm_and_a_second_ctrl_c_stop_the_container_and_leave_no_client(
    provider: tuple[Holding, str],
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
) -> None:
    fake, api_base = provider
    fake.message_at = 1
    submit_one()
    clients = docker_clients()
    with machine(workers) as (before, temp):
        term = start_loop(workers, store, api_base, tmp_path / "term.log", temp, "--interval", "1")
        assert fake.arrived.wait(WAIT_SECONDS * 3), "the loop never reached the provider"
        term.send_signal(signal.SIGTERM)
        fake.release.set()
        assert wait_for_exit(term, STOP_SECONDS) == 130
        assert sandbox_objects() == before[:2]
        assert docker_clients() == clients

        fake.release.clear()
        fake.arrived.clear()
        fake.message_at = fake._answered + 1
        again = start_in_own_group(workers, store, api_base, tmp_path / "two.log", temp)
        assert fake.arrived.wait(WAIT_SECONDS * 3), "the loop never reached the provider"
        os.killpg(again.pid, signal.SIGINT)
        time.sleep(1)
        os.killpg(again.pid, signal.SIGINT)
        fake.release.set()
        assert wait_for_exit(again, STOP_SECONDS) == 130
        assert sandbox_objects() == before[:2]
    assert leftovers() == []
    assert docker_clients() == clients
