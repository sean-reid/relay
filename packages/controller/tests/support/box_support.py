"""What the Go and Rust sandbox tests share: a box over the real image, runs in it, toy trees."""

import os
import shutil
from pathlib import Path

import pytest

from relay_controller.container import DockerSandbox
from relay_controller.dockerio import available
from relay_controller.environments import Sandboxes


def sandbox_for(environment: str) -> DockerSandbox:
    os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
    if not available():
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker is not available")
        pytest.skip("Docker is not available")
    return Sandboxes().get(environment)


def run(
    box: DockerSandbox, tree: Path, script: str, tmp_path: Path, seconds: float = 120
) -> tuple[int | None, str]:
    """Run `script` in the sandbox over `tree`; the status is None when `seconds` ran out."""
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "log"
    status = box.run(
        ["sh", "-c", script],
        tree,
        env={},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=seconds,
        log=log,
    )
    return status, log.read_text(errors="replace")


def copy_of(source: Path, tmp_path: Path) -> Path:
    """A copy of the toy tree at `source` under `tmp_path`."""
    root = tmp_path / "tree"
    shutil.copytree(source, root)
    return root


def files_of(source: Path, prefix: str) -> dict[str, str]:
    """The toy tree's files by path under `prefix`, for a tree built from text."""
    return {
        f"{prefix}/{path.relative_to(source).as_posix()}": path.read_text()
        for path in sorted(source.rglob("*"))
        if path.is_file()
    }
