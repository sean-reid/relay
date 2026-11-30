"""relay-worker loop while Docker is away, and the labels it puts on what it starts."""

import contextlib
import itertools
import json
import os
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from loop_harness import Machine, states
from loop_harness import machine as machine
from loop_harness import submit as submit
from spend_support import leave

from relay_controller import container
from relay_controller.dockerio import SandboxError, available
from relay_controller.environments import Sandboxes
from relay_controller.orphans import Swept
from relay_controller.sandbox_labels import INSTANCE, SANDBOX, STORE, sandbox_labels
from relay_domain.states import RunState
from relay_gateway.admission import month_scope, run_scope, task_scope
from relay_worker import loop_main
from relay_worker.loop_holds import DOCKER_REASON
from relay_worker.loop_main import make_sandboxes


def notices(machine: Machine) -> list[dict[str, Any]]:
    path = machine.store.root / "loop" / "notices.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_with_no_docker_at_start_a_run_is_held_and_no_attempt_is_made(
    machine: Machine, submit: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop_main, "available", available)
    run_id = submit("one")
    assert machine.run() == 0
    assert machine.sandbox.calls == []
    assert machine.store.attempts(run_id, "api") == ()
    assert machine.store.run(run_id).state is RunState.QUEUED
    assert "serving" not in machine.order
    (notice,) = notices(machine)
    assert (notice["run_id"], notice["reason"]) == (run_id, DOCKER_REASON)
    beat = json.loads((machine.store.root / "loop" / "heartbeat.json").read_text())
    assert beat["last"] == f"held {run_id}: {DOCKER_REASON}"


def test_runs_wait_through_an_outage_with_one_notice_and_go_on_when_docker_is_back(
    machine: Machine, submit: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = {"up": False}
    monkeypatch.setattr(loop_main, "available", lambda: daemon["up"])
    swept: list[bool] = []

    def sweep(store: str, instance: str, *, all_states: bool) -> Swept:
        if not daemon["up"]:
            raise SandboxError("Docker is away")
        swept.append(all_states)
        machine.order.append("swept")
        return Swept(0, 0, 0)

    monkeypatch.setattr(loop_main, "sweep", sweep)
    run_id = submit("one")
    month = machine.clock.now.strftime("%Y-%m")
    leave(machine.store, run_id, "api", 9, settled=700, month=month)
    naps: list[float] = []
    seen: dict[str, Any] = {}
    before: dict[str, int] = {}

    def first_attempt(call: dict[str, Any]) -> None:
        ledger = machine.gateways[0].ledger
        before["month"] = ledger.allowance(month_scope(month)).settled
        before["run"] = ledger.allowance(run_scope(run_id)).settled
        before["task"] = ledger.allowance(task_scope(run_id, "api")).settled

    machine.before_post = first_attempt

    def sleep(seconds: float) -> None:
        machine.clock.sleep(seconds)
        naps.append(seconds)
        if len(naps) == 3:
            seen["calls"], seen["notices"] = len(machine.sandbox.calls), len(notices(machine))
            daemon["up"] = True
        if machine.store.run(run_id).state is RunState.PUBLISHING:
            os.kill(os.getpid(), signal.SIGINT)

    assert machine.run(once=False, sleep=sleep, interval=600) == 0
    assert before == {"month": 700, "run": 700, "task": 700}
    assert swept[0] is True
    assert True not in swept[1:]
    assert machine.order.index("swept") < machine.order.index("serving")
    assert naps[:3] == [15, 30, 60]
    assert seen == {"calls": 0, "notices": 1}
    assert [n["reason"] for n in notices(machine)].count(DOCKER_REASON) == 1
    assert machine.store.attempts(run_id, "api")[-1].number == 1
    assert machine.worked() == [run_id]
    assert machine.order.index("run_loop") < machine.order.index("serving")
    assert any("Docker answers again" in line for line in machine.said)
    assert machine.store.run(run_id).state is RunState.PUBLISHING


def test_a_failing_image_build_is_that_runs_step_failing_and_never_an_attempt(
    machine: Machine, submit: Callable[..., str]
) -> None:
    def build(*args: Any) -> str:
        raise SandboxError("docker build failed: no space left")

    run_id = submit("one", "lean@4.36.0")
    machine.run(sandboxes=Sandboxes(machine.sandbox, build=build))
    assert machine.sandbox.calls == []
    assert machine.store.attempts(run_id, "api") == ()
    assert machine.store.tasks(run_id) == ()
    assert states(machine, run_id) == [RunState.QUEUED]
    (notice,) = notices(machine)
    assert notice["reason"] == "this run keeps failing in the controller (SandboxError)"


def test_the_store_labels_reach_the_sweep_and_the_sandboxes_the_loop_builds(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    swept: list[tuple[str, str, bool]] = []
    built: list[dict[str, str]] = []
    real = loop_main.make_sandboxes

    def sweep(store: str, instance: str, *, all_states: bool) -> Swept:
        swept.append((store, instance, all_states))
        return Swept(0, 0, 0)

    def make(labels: dict[str, str]) -> Sandboxes:
        built.append(labels)
        return real(labels)

    monkeypatch.setattr(loop_main, "sweep", sweep)
    monkeypatch.setattr(loop_main, "make_sandboxes", make)
    machine.run(sandboxes=None)
    labels = sandbox_labels(machine.store.scratch.root)
    assert built == [labels]
    assert swept == [(labels[STORE], labels[INSTANCE], True)]


def test_a_container_the_loop_creates_carries_the_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    labels = {STORE: "0123456789abcdef", INSTANCE: "instance-1"}
    calls: list[tuple[str, ...]] = []

    def docker(*args: str, **options: Any) -> str:
        calls.append(args)
        if args[0] == "create":
            raise SandboxError("stopped at create")
        return ""

    monkeypatch.setattr(loop_main, "build_image", lambda *args, **options: "relay-python:test")
    monkeypatch.setattr(container, "docker", docker)
    monkeypatch.setattr(container, "_host_ids", lambda: (1000, 1000))
    tree, out = tmp_path / "tree", tmp_path / "out"
    tree.mkdir()
    out.mkdir()
    (tree / "file.txt").write_text("x")
    sandbox = make_sandboxes(labels).get("shell@project")
    with pytest.raises(SandboxError, match="stopped at create"):
        sandbox.run(
            ["true"],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=5,
            log=tmp_path / "log",
        )
    (create,) = [args for args in calls if args[0] == "create"]
    pairs = list(itertools.pairwise(create))
    for label in (f"{STORE}={labels[STORE]}", f"{INSTANCE}=instance-1", f"{SANDBOX}=1"):
        assert ("--label", label) in pairs


def broken_seeding(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any) -> None:
        raise OSError("the store did not answer")

    monkeypatch.setattr(loop_main, "Seeding", broken)


def test_a_failure_while_seeding_at_the_start_ends_the_process_before_any_attempt(
    machine: Machine, submit: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    broken_seeding(monkeypatch)
    run_id = submit("one")
    with pytest.raises(OSError, match="did not answer"):
        machine.run(once=False)
    assert len(machine.gateways) == 1
    assert machine.sandbox.calls == []
    assert machine.store.attempts(run_id, "api") == ()


def test_a_failure_while_seeding_once_docker_is_back_ends_the_loop_with_the_gateway_status(
    machine: Machine, submit: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = {"up": False}
    monkeypatch.setattr(loop_main, "available", lambda: daemon["up"])
    broken_seeding(monkeypatch)
    run_id = submit("one")

    def sleep(seconds: float) -> None:
        machine.clock.sleep(seconds)
        daemon["up"] = True

    assert machine.run(once=False, sleep=sleep, interval=600) == loop_main.GATEWAY_DIED
    assert len(machine.gateways) == 1
    assert machine.sandbox.calls == []
    assert machine.store.attempts(run_id, "api") == ()
    assert "the store did not answer" in machine.said[-1]


def test_a_gateway_whose_seeding_failed_is_never_started_again(
    machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[int] = []
    real = loop_main.serving  # type: ignore[attr-defined]

    def counted(**options: Any) -> Any:
        started.append(1)
        return real(**options)

    def broken(handle: Any) -> Any:
        raise OSError("the store did not answer")

    monkeypatch.setattr(loop_main, "serving", counted)
    monkeypatch.setattr(loop_main, "bind_address", lambda: "127.0.0.1")
    with contextlib.ExitStack() as stack:
        gateway = loop_main._Gateway(stack, machine.store.scratch, None, broken)
        for _ in range(2):
            with pytest.raises(OSError, match="did not answer"):
                gateway.get()
        assert started == [1]
        assert gateway.died
