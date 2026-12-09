"""The memory a container gets on this machine: the environment's figure, or what is left of the
machine's after the reserve for what runs beside it."""

from pathlib import Path
from typing import Any

import pytest

from relay_controller import container, environments, sandbox_memory
from relay_controller.container import DockerSandbox
from relay_controller.container_start import Finished
from relay_controller.dockerio import SandboxError
from relay_controller.lean_container import _by_phase, _ended
from relay_controller.lean_steps import Ended, Step
from relay_controller.sandbox_memory import (
    FLOOR,
    GIB,
    MEMORY_KILLED,
    MIB,
    RESERVE,
    limit_for,
    machine_memory,
    size_of,
)

T4G_LARGE = 7_969_177 * 1024
SMALL = T4G_LARGE - RESERVE


def meminfo(path: Path, kilobytes: int) -> Path:
    path.write_text(f"MemTotal:       {kilobytes} kB\nMemFree:        1 kB\n", encoding="ascii")
    return path


@pytest.mark.parametrize(
    ("text", "size"),
    [("512m", 512 * MIB), ("2g", 2 * GIB), ("10G", 10 * GIB), ("4096", 4096), ("64k", 65536)],
)
def test_a_docker_size_is_read_in_bytes(text: str, size: int) -> None:
    assert size_of(text) == size


@pytest.mark.parametrize("text", ["", "g", "1.5g", "10 g", "-1g", "10t"])
def test_a_text_that_is_not_a_size_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="memory size"):
        size_of(text)


def test_the_reserve_is_what_runs_beside_a_container() -> None:
    assert RESERVE == (512 + 300 + 600 + 128) * MIB


def test_a_machine_that_can_give_the_figure_leaves_it_as_it_is() -> None:
    found = limit_for("2g", T4G_LARGE)
    assert (found.wanted, found.applied, found.lowered) == (2 * GIB, 2 * GIB, False)
    assert found.option == "2g"
    assert found.killed() == MEMORY_KILLED


def test_the_eight_gigabyte_instance_gives_lean_what_is_left_after_the_reserve() -> None:
    found = limit_for("10g", T4G_LARGE)
    assert found.applied == SMALL
    assert found.lowered
    assert found.option == str(SMALL)
    assert 6.0 * GIB < found.applied < 6.2 * GIB


def test_a_machine_with_more_than_the_figure_and_the_reserve_does_not_lower_it() -> None:
    assert not limit_for("10g", 16 * GIB).lowered
    assert limit_for("10g", 10 * GIB + RESERVE).applied == 10 * GIB
    assert limit_for("10g", 10 * GIB + RESERVE - 1).applied == 10 * GIB + RESERVE - 1 - RESERVE


def test_a_machine_too_small_for_the_reserve_still_gives_the_floor() -> None:
    assert limit_for("2g", 1 * GIB).applied == FLOOR
    assert limit_for("256m", 1 * GIB).applied == 256 * MIB


def test_a_machine_whose_memory_is_unknown_leaves_the_figure() -> None:
    found = limit_for("10g", None)
    assert (found.applied, found.lowered, found.killed()) == (10 * GIB, False, MEMORY_KILLED)


def test_a_lowered_limit_says_what_it_is_what_the_machine_has_and_what_a_bigger_one_would_allow() -> (
    None
):
    said = limit_for("10g", T4G_LARGE).killed()
    assert said.startswith(MEMORY_KILLED)
    assert "6.1 GB, all this machine can give of its 7.6 GB" in said
    assert "the environment allows 10.0 GB" in said
    assert "a machine with more memory would help" in said


def test_the_machines_memory_is_the_kernels_total(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", 7_969_177))
    assert machine_memory() == T4G_LARGE


def test_without_a_kernel_figure_the_machines_memory_is_what_docker_says(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", tmp_path / "none")
    asked: list[tuple[str, ...]] = []

    def docker(*args: str, **options: Any) -> str:
        asked.append(args)
        return "16786956288\n"

    assert machine_memory(docker) == 16786956288
    assert asked == [("info", "--format", "{{.MemTotal}}")]


@pytest.mark.parametrize("answer", ["", "unknown", "-"])
def test_a_figure_nobody_gives_leaves_the_machines_memory_unknown(
    tmp_path: Path, monkeypatch: Any, answer: str
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", tmp_path / "none")
    assert machine_memory(lambda *a, **o: answer) is None

    def broken(*args: str, **options: Any) -> str:
        raise SandboxError("no docker")

    assert machine_memory(broken) is None
    assert machine_memory() is None


def lowered_sandbox(
    tmp_path: Path, monkeypatch: Any, calls: list[tuple[str, ...]]
) -> DockerSandbox:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", 7_969_177))

    def docker(*args: str, **options: Any) -> str:
        calls.append(args)
        return "[]"

    monkeypatch.setattr(container, "docker", docker)
    return DockerSandbox("relay-lean-sandbox:x", memory="10g")


def test_a_container_is_created_with_the_lowered_limit_and_no_swap(
    tmp_path: Path, monkeypatch: Any
) -> None:
    calls: list[tuple[str, ...]] = []
    sandbox = lowered_sandbox(tmp_path, monkeypatch, calls)
    sandbox._create("relay-run-x", ["true"], [], {}, "none", [])
    (create,) = [call for call in calls if call[0] == "create"]
    at = create.index("--memory")
    assert create[at : at + 4] == ("--memory", str(SMALL), "--memory-swap", str(SMALL))


def test_a_container_that_stands_keeps_the_environments_own_text(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", 33_554_432))
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(container, "docker", lambda *a, **o: calls.append(a) or "[]")
    DockerSandbox("relay-lean-sandbox:x", memory="10g")._create(
        "relay-run-x", ["true"], [], {}, "none", []
    )
    create = next(call for call in calls if call[0] == "create")
    at = create.index("--memory")
    assert create[at : at + 4] == ("--memory", "10g", "--memory-swap", "10g")


def test_the_settings_digest_has_the_limit_the_machine_gives(
    tmp_path: Path, monkeypatch: Any
) -> None:
    calls: list[tuple[str, ...]] = []
    assert lowered_sandbox(tmp_path, monkeypatch, calls).settings()["memory"] == str(SMALL)
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "big", 33_554_432))
    assert DockerSandbox("x:y", memory="10g").settings()["memory"] == "10g"


def test_the_environment_note_gives_the_figure_this_machine_gives(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", 7_969_177))
    note = environments.note_of("lean@4.36.0")
    assert "limited to 10 GB" not in note
    assert "limited to 6.1 GB here, because this machine has 7.6 GB" in note
    assert "usually given 10.0 GB" in note
    other = environments.note_of("shell@project")
    assert "limited to 2 GB" in other


def test_the_environment_note_is_the_environments_own_on_a_machine_that_can_give_it(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", 33_554_432))
    assert environments.note_of("lean@4.36.0") == environments.ENVIRONMENTS["lean@4.36.0"].note


def test_a_lean_build_the_lowered_limit_killed_says_so() -> None:
    limit = limit_for("10g", T4G_LARGE)
    step = _ended(Finished(137, True, "sha256:" + "a" * 64, limit=limit), 60, "build")
    assert step.ended is Ended.OUT_OF_MEMORY
    assert step.detail == limit.killed()
    early = _by_phase(Step(step.ended, step.status, step.detail), False)
    assert early.detail.startswith("the build was killed by the memory limit before the proof")
    assert early.detail.endswith("a machine with more memory would help)")


def test_a_lean_build_killed_by_a_limit_that_stands_keeps_its_old_words() -> None:
    step = _ended(Finished(137, True), 60, "build")
    assert step.detail == MEMORY_KILLED
    early = _by_phase(step, False)
    assert early.detail == "the build was killed by the memory limit before the proof compiled"
