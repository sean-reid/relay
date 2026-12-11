"""The ops image through its real sandbox, and a toy script project to check in it."""

from pathlib import Path

import pytest
from box_support import copy_of, files_of, sandbox_for
from box_support import run as run

from relay_controller.container import DockerSandbox

OPS = "ops@1"
TOY = Path(__file__).parent / "ops_toy"


@pytest.fixture(scope="module")
def ops_box() -> DockerSandbox:
    return sandbox_for(OPS)


def toy_tree(tmp_path: Path) -> Path:
    """A copy of the toy project: a script, its bats tests and a workflow."""
    return copy_of(TOY / "tree", tmp_path)


def toy_files(prefix: str) -> dict[str, str]:
    """The toy project's files by path under `prefix`, for a tree built from text."""
    return files_of(TOY / "tree", prefix)
