"""The CPUs and the cgroup a sandbox container gets."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from relay_controller import container, sandbox_cpu
from relay_controller.container import DockerSandbox
from relay_controller.environments import ENVIRONMENTS, Sandboxes
from relay_controller.sandbox_cpu import CGROUP_PARENT, limit_cpus, machine_cpus
from relay_controller.sandbox_memory import RESERVE

ROOT = Path(__file__).resolve().parents[3]
WORKER = ROOT / "infra" / "worker"


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(CGROUP_PARENT, raising=False)
    sandbox_cpu.forget()
    yield
    sandbox_cpu.forget()


def machine_of(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(count)), raising=False)


def created(monkeypatch: pytest.MonkeyPatch, sandbox: DockerSandbox) -> tuple[str, ...]:
    calls: list[tuple[str, ...]] = []

    def docker(*args: str, **options: Any) -> str:
        calls.append(args)
        return "[]"

    monkeypatch.setattr(container, "docker", docker)
    sandbox._create("relay-run-x", ["true"], [], {}, "none", [])
    return next(call for call in calls if call[0] == "create")


def value(args: tuple[str, ...], flag: str) -> str:
    return args[args.index(flag) + 1]


def test_the_environment_table_weighs_each_environment() -> None:
    weights = {name: spec.cpus for name, spec in ENVIRONMENTS.items()}
    heavy = {"go@1.27", "rust@1.100", "node@26-browser"}
    assert {name for name, weight in weights.items() if weight == 2} == heavy
    assert {weight for name, weight in weights.items() if name not in heavy} == {1}


def test_a_container_gets_its_environments_weight(monkeypatch: pytest.MonkeyPatch) -> None:
    machine_of(monkeypatch, 8)
    boxes = Sandboxes(build=lambda dockerfile, name, seconds, args: f"{name}:test")
    assert value(created(monkeypatch, boxes.get("go@1.27")), "--cpus") == "2"
    assert value(created(monkeypatch, boxes.get("lean@4.36.0")), "--cpus") == "1"
    assert value(created(monkeypatch, boxes.get("generic@1")), "--cpus") == "1"


@pytest.mark.parametrize(("machine", "limit"), [(1, "1"), (2, "1"), (3, "2"), (8, "2")])
def test_a_container_leaves_the_loop_a_core(
    monkeypatch: pytest.MonkeyPatch, machine: int, limit: str
) -> None:
    machine_of(monkeypatch, machine)
    args = created(monkeypatch, DockerSandbox("relay-x:y", cpus=2))
    assert value(args, "--cpus") == limit


def test_the_count_comes_from_docker_where_the_kernel_does_not_say(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(os, "sched_getaffinity", raising=False)
    assert machine_cpus(lambda *a, **o: "4\n") == 4
    assert limit_cpus(2) == 2


@pytest.mark.parametrize("answer", ["", "unknown", "0"])
def test_a_count_nobody_gives_leaves_the_container_unlimited(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    monkeypatch.delattr(os, "sched_getaffinity", raising=False)
    assert limit_cpus(2, lambda *a, **o: answer) is None
    assert limit_cpus(2) is None


def test_no_cgroup_parent_is_passed_unless_the_worker_names_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine_of(monkeypatch, 2)
    assert "--cgroup-parent" not in created(monkeypatch, DockerSandbox("relay-x:y"))
    monkeypatch.setenv(CGROUP_PARENT, "relay-sandboxes.slice")
    args = created(monkeypatch, DockerSandbox("relay-x:y"))
    assert value(args, "--cgroup-parent") == "relay-sandboxes.slice"


def test_the_worker_unit_names_the_parent_the_controller_reads() -> None:
    unit = (WORKER / "relay-worker.service").read_text(encoding="utf-8")
    assert f"Environment={CGROUP_PARENT}=relay-sandboxes.slice\n" in unit
    assert (WORKER / "relay-sandboxes.slice").is_file()


def test_the_slice_leaves_the_reserve_the_controller_counts() -> None:
    sync = (WORKER / "relay-sync-host").read_text(encoding="utf-8")
    assert f"RESERVE_MIB={RESERVE >> 20}\n" in sync
