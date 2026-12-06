"""The Node image through its real sandbox, and a toy project with a committed npm cache."""

from pathlib import Path

import pytest
from box_support import copy_of, sandbox_for
from box_support import run as run

from relay_controller.container import DockerSandbox

NODE = "node@26"
TOY = Path(__file__).parent / "node_toy"
HELD_OUT = TOY / "heldout"


@pytest.fixture(scope="module")
def node_box() -> DockerSandbox:
    return sandbox_for(NODE)


def toy_tree(tmp_path: Path) -> Path:
    """A copy of the toy project: vitest, zod, esbuild and typescript, installed from its cache."""
    return copy_of(TOY / "tree", tmp_path)
