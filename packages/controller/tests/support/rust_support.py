"""The Rust image through its real sandbox, and a vendored toy crate to build in it."""

from pathlib import Path

import pytest
from box_support import copy_of, files_of, sandbox_for
from box_support import run as run

from relay_controller.container import DockerSandbox

RUST = "rust@1.100"
TOY = Path(__file__).parent / "rust_toy"
HELD_OUT = TOY / "heldout"


@pytest.fixture(scope="module")
def rust_box() -> DockerSandbox:
    return sandbox_for(RUST)


def toy_tree(tmp_path: Path) -> Path:
    """A copy of the toy crate: two vendored dependencies and committed tests."""
    return copy_of(TOY / "tree", tmp_path)


def toy_files(prefix: str) -> dict[str, str]:
    """The toy crate's files by path under `prefix`, for a tree built from text."""
    return files_of(TOY / "tree", prefix)
