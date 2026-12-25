"""The memory a container gets on this machine: the environment's figure, or what is left of the
machine's after the reserve for what runs beside it."""

import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from relay_controller import container, environments, sandbox_memory
from relay_controller.container import DockerSandbox
from relay_controller.container_start import Finished
from relay_controller.deps import ECOSYSTEMS
from relay_controller.deps_types import Installed
from relay_controller.dockerio import SandboxError
from relay_controller.lean_container import _by_phase, ended
from relay_controller.lean_steps import Ended
from relay_controller.sandbox_memory import (
    FLOOR,
    GIB,
    MEMORY_KILLED,
    MIB,
    RESERVE,
    STEP,
    limit_for,
    machine_memory,
    shown,
    size_of,
)

T4G_LARGE = 7_969_177 * 1024
FOUR_GIB_KB = 4 * 1024 * 1024
SMALL = (T4G_LARGE - RESERVE) // STEP * STEP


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


def test_the_eight_gigabyte_instance_gives_a_ten_gigabyte_request_what_is_left() -> None:
    assert not limit_for(environments.ENVIRONMENTS["lean@4.36.0"].memory, T4G_LARGE).lowered
    found = limit_for("10g", T4G_LARGE)
    assert found.applied == SMALL
    assert found.applied % STEP == 0
    assert found.lowered
    assert found.option == str(SMALL)
    assert found.applied == 6 * GIB


def test_what_a_machine_can_spare_is_cut_down_to_a_whole_step() -> None:
    assert limit_for("10g", 8 * GIB + RESERVE + STEP - 1).applied == 8 * GIB
    assert limit_for("10g", 8 * GIB + RESERVE + STEP).applied == 8 * GIB + STEP
    assert limit_for("10g", 8 * GIB + RESERVE + 5 * MIB).applied % STEP == 0


def test_a_machine_with_more_than_the_figure_and_the_reserve_does_not_lower_it() -> None:
    assert not limit_for("10g", 16 * GIB).lowered
    assert limit_for("10g", 10 * GIB + RESERVE).applied == 10 * GIB
    assert limit_for("10g", 10 * GIB + RESERVE - 1).applied == 10 * GIB - STEP


def test_a_machine_too_small_for_the_reserve_still_gives_the_floor() -> None:
    assert limit_for("2g", 1 * GIB).applied == FLOOR
    assert limit_for("256m", 1 * GIB).applied == 256 * MIB


def test_a_lowered_limit_says_what_it_was_lowered_to_and_why_and_no_more() -> None:
    said = limit_for("10g", T4G_LARGE).killed()
    assert said == (
        f"{MEMORY_KILLED}: limit lowered from 10.0 GB to 6.0 GB because the machine has 7.6 GB"
    )
    assert "help" not in said


def test_a_limit_at_the_floor_has_its_own_words() -> None:
    said = limit_for("2g", 1 * GIB).line()
    assert said == (
        "limit lowered from 2.0 GB to the least a container is given, 0.5 GB, because the "
        "machine has 1.0 GB, which is no more than what runs beside a container needs"
    )


def test_a_limit_that_stands_says_only_that_the_limit_killed_it() -> None:
    assert limit_for("2g", T4G_LARGE).killed() == MEMORY_KILLED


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
    tmp_path: Path,
    monkeypatch: Any,
    calls: list[tuple[str, ...]],
    kilobytes: int = 7_969_177,
    memory: str = "10g",
) -> DockerSandbox:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", kilobytes))

    def docker(*args: str, **options: Any) -> str:
        calls.append(args)
        return "[]"

    monkeypatch.setattr(container, "docker", docker)
    return DockerSandbox("relay-lean-sandbox:x", memory=memory)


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

    def docker(*args: str, **options: Any) -> str:
        calls.append(args)
        return "[]"

    monkeypatch.setattr(container, "docker", docker)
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
    sandbox_memory.forget()
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "big", 33_554_432))
    assert DockerSandbox("x:y", memory="10g").settings()["memory"] == "10g"


def test_the_machine_is_read_once_per_process(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", 7_969_177))
    assert machine_memory() == T4G_LARGE
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "other", 33_554_432))
    assert machine_memory() == T4G_LARGE
    sandbox_memory.forget()
    assert machine_memory() == 33_554_432 * 1024


def test_the_settings_the_container_and_the_note_all_use_the_one_value(
    tmp_path: Path, monkeypatch: Any
) -> None:
    calls: list[tuple[str, ...]] = []
    lean = environments.environment("lean@4.36.0")
    sandbox = lowered_sandbox(tmp_path, monkeypatch, calls, FOUR_GIB_KB, lean.memory)
    sandbox._create("relay-run-x", ["true"], [], {}, "none", [])
    create = next(call for call in calls if call[0] == "create")
    option = create[create.index("--memory") + 1]
    assert sandbox.settings()["memory"] == option
    assert f"limited to {shown(int(option))} here" in environments.note_of("lean@4.36.0")


def test_a_launched_container_ends_with_the_limit_it_was_given(
    tmp_path: Path, monkeypatch: Any
) -> None:
    calls: list[tuple[str, ...]] = []
    sandbox = lowered_sandbox(tmp_path, monkeypatch, calls)
    monkeypatch.setattr(container, "start", lambda *a, **o: Finished(137, True))
    finished = sandbox._launch(["true"], [], {}, "none", 5, tmp_path / "log")
    assert finished.limit == limit_for("10g", T4G_LARGE)
    assert finished.lowered_kill
    assert finished.killed().endswith("because the machine has 7.6 GB")


def test_the_environment_note_gives_the_figure_this_machine_gives(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", FOUR_GIB_KB))
    note = environments.note_of("lean@4.36.0")
    assert "limited to 5 GB" not in note
    assert "limited to 2.4 GB here" in note
    assert "help" not in note
    assert "limited to 2 GB" in environments.note_of("shell@project")


def test_every_environment_note_and_every_ecosystem_note_gets_the_real_figure(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", 1_048_576))
    names = [name for name, spec in environments.ENVIRONMENTS.items() if spec.memory]
    assert names
    for name in names:
        wanted = limit_for(environments.ENVIRONMENTS[name].memory, 1 * GIB)
        assert wanted.lowered, name
        assert "limited to 0.5 GB here" in environments.note_of(name), name
    for eco in ECOSYSTEMS:
        for name in sorted(eco.environments):
            installed = Installed(eco, "k", "d", 3, tmp_path, "i")
            note = environments.note_of(name, installed)
            assert "limited to 0.5 GB here" in note, (eco.name, name)
            assert re.search(r"limited to \d+ GB", note) is None, (eco.name, name)


def test_a_note_that_has_no_figure_to_replace_fails_loudly(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", FOUR_GIB_KB))
    spec = environments.ENVIRONMENTS["lean@4.36.0"]
    monkeypatch.setitem(
        environments.ENVIRONMENTS, "lean@4.36.0", dataclasses.replace(spec, note="Lean is here.")
    )
    with pytest.raises(ValueError, match="no memory figure"):
        environments.note_of("lean@4.36.0")


def test_a_note_on_a_machine_that_can_give_the_figure_is_the_environments_own(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo(tmp_path / "meminfo", 33_554_432))
    assert environments.note_of("lean@4.36.0") == environments.ENVIRONMENTS["lean@4.36.0"].note


def test_a_lean_build_the_lowered_limit_killed_is_the_environments_fault() -> None:
    limit = limit_for("10g", T4G_LARGE)
    step = ended(Finished(137, True, "sha256:" + "a" * 64, limit=limit), 60, "build")
    assert step.ended is Ended.BROKEN
    assert step.detail == limit.killed()
    for ran in (False, True):
        assert _by_phase(step, ran) == step


def test_a_lean_build_killed_by_a_limit_that_stands_is_out_of_memory() -> None:
    step = ended(Finished(137, True), 60, "build")
    assert (step.ended, step.detail) == (Ended.OUT_OF_MEMORY, MEMORY_KILLED)
    early = _by_phase(step, False)
    assert early.detail == "the build was killed by the memory limit before the proof compiled"
    assert _by_phase(step, True) == step


def test_a_virtual_machine_of_dockers_own_leaves_the_loop_out_of_the_reserve() -> None:
    assert limit_for("10g", 8 * GIB, together=False).applied == 7 * GIB
    assert limit_for("10g", 8 * GIB, together=True).applied == 6 * GIB + 384 * MIB


@pytest.mark.parametrize(
    ("platform", "shares"), [("linux", True), ("darwin", False), ("win32", False)]
)
def test_the_loop_shares_the_containers_memory_except_on_docker_desktop(
    monkeypatch: Any, platform: str, shares: bool
) -> None:
    monkeypatch.setattr(sandbox_memory, "PLATFORM", platform)
    assert sandbox_memory.loop_shares_memory() is shares


@pytest.mark.parametrize(("platform", "applied"), [("linux", 6528 * MIB), ("darwin", 7 * GIB)])
def test_the_limit_now_follows_the_platform_whatever_answered_for_the_machine(
    tmp_path: Path, monkeypatch: Any, platform: str, applied: int
) -> None:
    monkeypatch.setattr(sandbox_memory, "PLATFORM", platform)
    monkeypatch.setattr(sandbox_memory, "MEMINFO", tmp_path / "none")
    assert sandbox_memory.limit_now("10g", lambda *a, **o: str(8 * GIB)).applied == applied


def test_a_machine_nobody_can_read_gives_no_limit_and_the_sandbox_cannot_run(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", tmp_path / "none")

    def broken(*args: str, **options: Any) -> str:
        if args[0] == "info":
            raise SandboxError("no docker")
        return "[]"

    monkeypatch.setattr(container, "docker", broken)
    with pytest.raises(sandbox_memory.MemoryUnreadableError, match="memory could not be read"):
        sandbox_memory.limit_now("10g", broken)
    sandbox = DockerSandbox("relay-lean-sandbox:x", memory="10g")
    for start in (
        lambda: sandbox.settings(),
        lambda: sandbox._create("relay-run-x", ["true"], [], {}, "none", []),
        lambda: sandbox._launch(["true"], [], {}, "none", 5, tmp_path / "log"),
    ):
        with pytest.raises(SandboxError, match="memory could not be read"):
            start()


def test_an_unreadable_machine_leaves_the_environment_note_as_it_is(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(sandbox_memory, "MEMINFO", tmp_path / "none")
    monkeypatch.setattr(environments, "docker", lambda *a, **o: "")
    note = environments.note_of("lean@4.36.0")
    assert note == environments.ENVIRONMENTS["lean@4.36.0"].note
