"""A driver that outlives the compiler the memory limit killed still reports the kill."""

from pathlib import Path

import pytest

from relay_controller.container import DockerSandbox
from relay_controller.lean_container import _ended
from relay_controller.lean_steps import EXIT_COMPILE_FAILED, Ended
from relay_controller.sandbox_memory import MEMORY_KILLED

pytestmark = pytest.mark.docker

SCRIPT = f"python -c 'x = b\"x\" * (400 << 20)'; exit {EXIT_COMPILE_FAILED}"


def test_a_driver_that_exits_compile_failed_after_the_limit_killed_its_child_is_out_of_memory(
    docker_image: str, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    log = tmp_path / "log"
    finished = DockerSandbox(docker_image, memory="64m").run_finished(
        ["sh", "-c", SCRIPT],
        work,
        env={},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=60,
        log=log,
    )
    assert (finished.status, finished.oom_killed) == (EXIT_COMPILE_FAILED, True)
    step = _ended(finished, 60, "build")
    assert (step.ended, step.detail) == (Ended.OUT_OF_MEMORY, MEMORY_KILLED)
