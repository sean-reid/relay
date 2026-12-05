"""The Go image through its real sandbox, and a vendored toy module to build in it."""

from pathlib import Path

import pytest
from box_support import copy_of, files_of, sandbox_for
from box_support import run as run

from relay_controller.container import DockerSandbox

GO = "go@1.27"
TOY = Path(__file__).parent / "go_toy"
HELD_OUT = TOY / "heldout"


@pytest.fixture(scope="module")
def go_box() -> DockerSandbox:
    return sandbox_for(GO)


def toy_tree(tmp_path: Path) -> Path:
    """A copy of the toy module: two vendored dependencies and a committed test."""
    return copy_of(TOY / "tree", tmp_path)


def toy_files(prefix: str) -> dict[str, str]:
    """The toy module's files by path under `prefix`, for a tree built from text."""
    return files_of(TOY / "tree", prefix)
