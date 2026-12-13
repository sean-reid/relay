"""The real driver's build step in a memory-limited container, with a stand-in for the compiler."""

from pathlib import Path

import pytest

from relay_controller.container import DockerSandbox, Finished
from relay_controller.lean_container import _ended
from relay_controller.lean_steps import EXIT_COMPILE_FAILED, EXIT_COMPILE_KILLED, Ended
from relay_controller.sandbox_memory import MEMORY_KILLED

pytestmark = pytest.mark.docker

IMAGE_DIR = Path(__file__).parents[3] / "images" / "lean" / "relay-lean"
MODULES = ("driver.py", "exportcompare.py", "exportmodel.py", "exportreader.py")
RUN = (
    "import sys; sys.path.insert(0, '/relay/in'); import driver; "
    "driver.LEAN = '/relay/in/lean'; sys.exit(driver.main(['build']))"
)
ALLOCATE = "exec python -c 'x = b\"x\" * (400 << 20)'"
TIMEOUT = 5


def build(docker_image: str, tmp_path: Path, compiler: str, seconds: int = 60) -> Finished:
    files = {name: IMAGE_DIR / name for name in MODULES}
    fake = tmp_path / "lean"
    fake.write_text(f"#!/bin/sh\n{compiler}\n")
    fake.chmod(0o755)
    (tmp_path / "Proof.lean").write_text("")
    (tmp_path / "Targets.json").write_text('[["t"]]')
    files |= {"lean": fake, "Proof.lean": tmp_path / "Proof.lean"}
    files["Targets.json"] = tmp_path / "Targets.json"
    out = tmp_path / "out"
    out.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    finished = DockerSandbox(docker_image, memory="64m").run_finished(
        ["python", "-c", RUN],
        work,
        env={},
        files=files,
        out=out,
        gateway_port=None,
        timeout_seconds=seconds,
        log=tmp_path / "log",
    )
    if finished.status == 1:
        pytest.fail(f"the driver crashed:\n{(tmp_path / 'log').read_text(errors='replace')}")
    return finished


def test_a_build_whose_compiler_the_limit_kills_is_out_of_memory_whatever_docker_flags(
    docker_image: str, tmp_path: Path
) -> None:
    finished = build(docker_image, tmp_path, ALLOCATE)
    assert finished.status == EXIT_COMPILE_KILLED
    step = _ended(finished, 60, "build")
    assert (step.ended, step.detail) == (Ended.OUT_OF_MEMORY, MEMORY_KILLED)


def test_a_build_whose_compiler_kills_itself_without_the_limit_is_a_compile_failure(
    docker_image: str, tmp_path: Path
) -> None:
    finished = build(docker_image, tmp_path, "kill -KILL $$")
    assert finished.status == EXIT_COMPILE_FAILED
    assert _ended(finished, 60, "build").ended is Ended.FAILED


def test_a_build_whose_compiler_exits_nonzero_is_still_a_compile_failure(
    docker_image: str, tmp_path: Path
) -> None:
    finished = build(docker_image, tmp_path, "exit 1")
    assert finished.status == EXIT_COMPILE_FAILED
    assert _ended(finished, 60, "build").ended is Ended.FAILED


def test_a_build_that_runs_out_of_time_is_a_timeout_and_not_out_of_memory(
    docker_image: str, tmp_path: Path
) -> None:
    finished = build(docker_image, tmp_path, "sleep 60", TIMEOUT)
    assert finished.status is None
    assert _ended(finished, TIMEOUT, "build").ended is Ended.TIMED_OUT
