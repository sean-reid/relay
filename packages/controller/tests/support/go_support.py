"""The Go image through its real sandbox, and a vendored toy module to build in it."""

import os
import shutil
from pathlib import Path

import pytest

from relay_controller.container import DockerSandbox
from relay_controller.dockerio import available
from relay_controller.environments import Sandboxes

GO = "go@1.27"
TOY = Path(__file__).parent / "go_toy"
HELD_OUT = TOY / "heldout"


@pytest.fixture(scope="module")
def go_box() -> DockerSandbox:
    os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
    if not available():
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker is not available")
        pytest.skip("Docker is not available")
    return Sandboxes().get(GO)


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


def toy_tree(tmp_path: Path) -> Path:
    """A copy of the toy module: two vendored dependencies and a committed test."""
    root = tmp_path / "tree"
    shutil.copytree(TOY / "tree", root)
    return root


def toy_files(prefix: str) -> dict[str, str]:
    """The toy module's files by path under `prefix`, for a tree built from text."""
    root = TOY / "tree"
    return {
        f"{prefix}/{path.relative_to(root).as_posix()}": path.read_text()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }
