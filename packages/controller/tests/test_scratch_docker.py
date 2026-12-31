"""Real containers that write past the scratch limit are stopped while they run."""

import time
from pathlib import Path

import pytest
from check_support import sh
from sandbox_fixtures import leftovers

from relay_controller import scratch_watch
from relay_controller.check_result import SCRATCH_OVER
from relay_controller.container import DockerSandbox, OverfilledError
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_domain.acceptance import CheckOutcome

pytestmark = pytest.mark.docker

MIB = 1 << 20
BOUND_SECONDS = 60


@pytest.fixture(autouse=True)
def small_scratch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scratch_watch, "MAX_INSTALLED_BYTES", 16 * MIB)
    monkeypatch.setattr(scratch_watch, "MAX_FILES", 500)


def sandbox(image: str) -> DockerSandbox:
    return DockerSandbox(image, max_bytes=4 * MIB, max_entries=100)


def writing(path: str, mib: int) -> str:
    return f"dd if=/dev/zero of={path} bs=1M count={mib} 2>/dev/null; sleep 300"


@pytest.mark.parametrize(
    ("path", "target"), [("/work/big", "/work"), ("/relay/out/big", "/relay/out")]
)
def test_a_session_that_writes_past_the_limit_is_killed_and_refused(
    docker_image: str, tree: Path, out: Path, tmp_path: Path, path: str, target: str
) -> None:
    started = time.monotonic()
    with pytest.raises(OverfilledError) as caught:
        sandbox(docker_image).run(
            ["sh", "-c", writing(path, 64)],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=240,
            log=tmp_path / "log",
        )
    assert time.monotonic() - started < BOUND_SECONDS
    assert str(caught.value).startswith(f"{SCRATCH_OVER}: it wrote over 16 MiB to {target} (")
    assert not (tree / "big").exists()
    assert leftovers() == []


def test_a_session_that_makes_too_many_files_is_killed(
    docker_image: str, tree: Path, out: Path, tmp_path: Path
) -> None:
    script = "i=0; while [ $i -lt 3000 ]; do : > /work/f$i; i=$((i+1)); done; sleep 300"
    started = time.monotonic()
    with pytest.raises(OverfilledError, match="it wrote over 500 files and directories"):
        sandbox(docker_image).run(
            ["sh", "-c", script],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=240,
            log=tmp_path / "log",
        )
    assert time.monotonic() - started < BOUND_SECONDS
    assert leftovers() == []


def test_a_check_that_writes_past_the_limit_fails_with_the_size(
    docker_image: str, tree: Path, tmp_path: Path
) -> None:
    runner = ContainerRunner(Sandboxes(sandbox(docker_image)))
    started = time.monotonic()
    executed = runner.execute(sh(writing("/work/big", 64)), tree, tmp_path / "log")
    assert time.monotonic() - started < BOUND_SECONDS
    assert executed.outcome is CheckOutcome.FAILED
    assert executed.fault is None
    assert executed.detail.startswith(f"{SCRATCH_OVER}: it wrote over 16 MiB to /work (")
    assert leftovers() == []


def test_a_container_under_the_limit_is_untouched(
    docker_image: str, tree: Path, out: Path, tmp_path: Path
) -> None:
    script = (
        "dd if=/dev/zero of=/work/kept bs=1M count=3 2>/dev/null; "
        "dd if=/dev/zero of=/relay/out/kept bs=1M count=3 2>/dev/null; sleep 2"
    )
    finished = sandbox(docker_image).run_finished(
        ["sh", "-c", script],
        tree,
        env={},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=240,
        log=tmp_path / "log",
    )
    assert (finished.status, finished.overfilled, finished.crowded) == (0, "", "")
    assert (tree / "kept").stat().st_size == 3 * MIB
    assert (out / "kept").stat().st_size == 3 * MIB


@pytest.mark.skipif(
    not Path("/sys/fs/cgroup/cgroup.controllers").exists(),
    reason="the files a container holds open are read from its cgroup on the host",
)
def test_a_session_that_writes_to_a_deleted_file_is_killed(
    docker_image: str, tree: Path, out: Path, tmp_path: Path
) -> None:
    script = "exec 3>/work/gone; rm /work/gone; dd if=/dev/zero bs=1M count=64 >&3; sleep 300"
    started = time.monotonic()
    with pytest.raises(OverfilledError, match="it wrote over 16 MiB to /work"):
        sandbox(docker_image).run(
            ["sh", "-c", script],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=240,
            log=tmp_path / "log",
        )
    assert time.monotonic() - started < BOUND_SECONDS
    assert leftovers() == []
