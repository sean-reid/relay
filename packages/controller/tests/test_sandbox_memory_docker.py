"""A candidate that allocates past the limit a small machine gives is killed with the reason that
names the limit and the machine, and the process that started it is not touched."""

import os
from pathlib import Path

import pytest
from sandbox_fixtures import leftovers

from relay_controller import sandbox_memory
from relay_controller.container import DockerSandbox
from relay_controller.sandbox_memory import GIB, MEMORY_KILLED, MIB, RESERVE

pytestmark = pytest.mark.docker

ALLOCATE = "import sys\nchunks = []\nwhile True:\n    chunks.append(bytearray(64 << 20))\n"


@pytest.fixture
def small_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    """A machine whose memory leaves 600 MB after the reserve."""
    total = RESERVE + 600 * MIB
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: {total >> 10} kB\n", encoding="ascii")
    monkeypatch.setattr(sandbox_memory, "MEMINFO", meminfo)
    return total


def test_a_candidate_that_allocates_past_the_lowered_limit_is_killed_with_the_reason(
    docker_image: str, tree: Path, out: Path, tmp_path: Path, small_machine: int
) -> None:
    sandbox = DockerSandbox(docker_image, memory="4g")
    before = os.getpid()
    finished = sandbox.run_finished(
        ["python", "-c", ALLOCATE],
        tree,
        env={},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=60,
        log=tmp_path / "log",
    )
    assert finished.oom_killed
    assert finished.limit is not None
    assert finished.limit.applied == 600 * MIB
    said = finished.killed()
    assert said.startswith(MEMORY_KILLED)
    assert f"{600 * MIB / GIB:.1f} GB, all this machine can give" in said
    assert f"of its {small_machine / GIB:.1f} GB" in said
    assert "the environment allows 4.0 GB" in said
    assert os.getpid() == before
    assert leftovers() == []


def test_a_candidate_inside_the_lowered_limit_runs_and_a_second_run_after_a_kill_works(
    docker_image: str, tree: Path, out: Path, tmp_path: Path, small_machine: int
) -> None:
    sandbox = DockerSandbox(docker_image, memory="4g")
    options = {
        "env": {},
        "files": {},
        "out": out,
        "gateway_port": None,
        "timeout_seconds": 60,
    }
    killed = sandbox.run_finished(
        ["python", "-c", ALLOCATE],
        tree,
        log=tmp_path / "one",
        **options,  # type: ignore[arg-type]
    )
    fine = sandbox.run_finished(
        ["python", "-c", "x = bytearray(100 << 20)"],
        tree,
        log=tmp_path / "two",
        **options,  # type: ignore[arg-type]
    )
    assert killed.oom_killed
    assert (fine.status, fine.oom_killed) == (0, False)
    assert leftovers() == []
