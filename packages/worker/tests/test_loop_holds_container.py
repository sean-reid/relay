"""The month hold and the periodic sweep over real containers: the loop as a child process against
a fake provider this process holds. Each test removes exactly what it created, by snapshot."""

import json
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from journal_support import Holding
from kill_support import (
    ANSWERED,
    CONSOLE_SCRIPT,
    RESERVED,
    child_env,
    clean_up,
    evidence_files,
    own_temp,
    sandbox_objects,
    snapshot,
    wait_until,
)
from kill_support import provider as provider
from kill_support import workers as workers
from sandbox_fixtures import OWN, OWN_LABEL, leftovers
from sandbox_fixtures import net_mode as net_mode

from relay_controller.dockerio import docker
from relay_controller.orphans import sweep
from relay_controller.sandbox_labels import INSTANCE, SANDBOX, STORE, store_label
from relay_domain.routes import STANDARD_MODEL
from relay_domain.states import RunState
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from relay_worker.loop_sweep import SWEEP_EVERY, PeriodicSweep
from relay_worker.month_hold import MONTH_ACTOR, held_for_month, month_reason

pytestmark = pytest.mark.docker

STOP_SECONDS = 90
# An attempt makes two requests. The second is admitted only with RESERVED free after the first
# settled, and with every route on the standard model at 1000 output tokens the loop needs
# 10_000_000 free to start anything, so this funds exactly one attempt.
LIMIT_NANOS = 33_200_000
LIMIT_USD = "0.0332"
assert ANSWERED + RESERVED <= LIMIT_NANOS < 2 * ANSWERED + 10_000_000


@contextmanager
def machine(
    workers: list[subprocess.Popen[bytes]],
) -> Iterator[tuple[tuple[set[str], set[str], set[Path]], Path | None]]:
    """The snapshot to clean up to and the worker's own temporary directory."""
    before, temp = snapshot(), own_temp()
    try:
        yield before, temp
    finally:
        for process in workers:
            process.kill()
            process.wait(30)
        clean_up(before, temp)


# Funds for exactly one attempt only mean one run publishes when attempts go one after the other.
def start_loop(
    started: list[subprocess.Popen[bytes]],
    store: LocalStore,
    api_base: str,
    log: Path,
    temp: Path | None,
) -> subprocess.Popen[bytes]:
    argv = [
        str(CONSOLE_SCRIPT),
        "loop",
        "--store",
        str(store.root),
        "--month-limit-usd",
        LIMIT_USD,
        "--model",
        STANDARD_MODEL,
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
        process = subprocess.Popen(argv, stdout=sink, stderr=subprocess.STDOUT, env=child_env(temp))
    started.append(process)
    return process


def test_a_month_that_funds_one_attempt_starts_no_container_for_the_second_run(
    provider: tuple[Holding, str],
    workers: list[subprocess.Popen[bytes]],
    store: LocalStore,
    submit_one: Callable[..., str],
    tmp_path: Path,
    net_mode: str,
) -> None:
    fake, api_base = provider
    runs = [
        submit_one(manifest=lambda run, name=name: run.update(project_id=f"loop-{name}"))
        for name in ("one", "two")
    ]
    control = file_backend(store.root).control
    with machine(workers) as (before, temp):
        child = start_loop(workers, store, api_base, tmp_path / "loop.log", temp)
        wait_until(lambda: control.store_control().paused, "the month hold")
        (worked,) = [r for r in runs if store.run(r).state is RunState.PUBLISHING]
        (idle,) = [r for r in runs if r != worked]
        asked = len(fake.sent())
        time.sleep(6)
        assert len(fake.sent()) == asked == 2
        assert sandbox_objects() == before[:2]
        child.send_signal(signal.SIGINT)
        assert child.wait(STOP_SECONDS) == 0, (tmp_path / "loop.log").read_text()
        assert sandbox_objects() == before[:2]
    assert leftovers() == []
    held = control.store_control()
    month = datetime.now(UTC).strftime("%Y-%m")
    assert (held.paused, held.changed_by, held_for_month(held)) == (True, MONTH_ACTOR, month)
    assert store.attempts(idle, "api") == ()
    assert store.run(idle).state is RunState.QUEUED
    assert evidence_files(store, idle) == []
    assert [item["requests"] for item in evidence_files(store, worked)] == [2]
    assert [q for run_id in runs for q in store.questions(run_id)] == []
    lines = (store.root / "loop" / "notices.jsonl").read_text().splitlines()
    reasons = [json.loads(line)["reason"] for line in lines]
    assert [reason for reason in reasons if reason.startswith("the model spending")] == [
        month_reason(month)
    ]


def decoy(image: str, *labels: str, running: bool = False) -> str:
    name = f"decoy-{uuid.uuid4().hex[:12]}"
    options = [item for label in (*labels, OWN_LABEL) for item in ("--label", label)]
    docker("create", "--name", name, *options, "--entrypoint", "sleep", image, "300")
    if running:
        docker("start", name)
    return name


def exists(name: str) -> bool:
    return docker("ps", "--all", "--quiet", "--filter", f"name=^{name}$").strip() != ""


def test_the_periodic_sweep_removes_this_stores_orphans_and_keeps_everything_else(
    docker_image: str, tmp_path: Path
) -> None:
    assert docker("ps", "--all", "--quiet", *OWN) == ""
    mine = store_label(tmp_path / "store")
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    said: list[str] = []
    made: list[str] = []
    try:
        orphan = decoy(docker_image, f"{SANDBOX}=1", f"{STORE}={mine}", f"{INSTANCE}=dead")
        elsewhere = decoy(docker_image, f"{SANDBOX}=1", f"{STORE}={'f' * 16}", f"{INSTANCE}=dead")
        unlabelled = decoy(docker_image, f"{SANDBOX}=1")
        live = decoy(
            docker_image, f"{SANDBOX}=1", f"{STORE}={mine}", f"{INSTANCE}=live", running=True
        )
        made += [orphan, elsewhere, unlabelled, live]
        sweeper = PeriodicSweep(
            lambda: sweep(mine, "live", all_states=False), lambda: True, said.append, now
        )
        sweeper(now + SWEEP_EVERY - timedelta(seconds=1))
        assert [exists(name) for name in made] == [True] * 4
        sweeper(now + SWEEP_EVERY)
        assert [exists(name) for name in made] == [False, True, True, True]
        assert said == ["swept 1 containers and 0 networks left behind while the loop ran"]
        sweeper(now + SWEEP_EVERY + timedelta(minutes=1))
        assert said == ["swept 1 containers and 0 networks left behind while the loop ran"]
    finally:
        for name in made:
            docker("rm", "--force", "--volumes", name, check=False)
    assert docker("ps", "--all", "--quiet", *OWN) == ""
