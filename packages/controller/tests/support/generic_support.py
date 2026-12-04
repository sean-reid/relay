"""A built generic image and the helpers to run commands in its real sandbox."""

import os
from pathlib import Path

import pytest

from relay_controller.container import DockerSandbox
from relay_controller.dockerio import available
from relay_controller.environments import Sandboxes


@pytest.fixture(scope="module")
def generic_box() -> DockerSandbox:
    os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
    if not available():
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker is not available")
        pytest.skip("Docker is not available")
    return Sandboxes().get("generic@1")


def run(box: DockerSandbox, tree: Path, script: str, tmp_path: Path) -> tuple[int | None, str]:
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
        timeout_seconds=300,
        log=log,
    )
    return status, log.read_text(errors="replace")


def tree_of(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "tree"
    root.mkdir()
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root
