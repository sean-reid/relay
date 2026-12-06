"""The Node image through its real sandbox, and a toy project with a committed npm cache."""

import hashlib
import os
import stat
from pathlib import Path

import pytest
from box_support import copy_of, sandbox_for
from box_support import run as run

from relay_controller.container import DockerSandbox
from relay_controller.dockerio import image_tag
from relay_controller.environments import ENVIRONMENTS

NODE = "node@26"
TOY = Path(__file__).parent / "node_toy"
HELD_OUT = TOY / "heldout"


@pytest.fixture(scope="module")
def node_box() -> DockerSandbox:
    return sandbox_for(NODE)


def toy_tree(tmp_path: Path) -> Path:
    """A copy of the toy project: vitest, zod, esbuild and typescript, installed from its cache."""
    return copy_of(TOY / "tree", tmp_path)


def limited_box(max_entries: int = 20_000, setup: tuple[str, ...] | None = None) -> DockerSandbox:
    """The node environment's sandbox with a smaller limit on the entries an attempt may add."""
    spec = ENVIRONMENTS[NODE]
    return DockerSandbox(
        image_tag(spec.image_dir / "Dockerfile", spec.image_name),
        memory=spec.memory,
        tmp_size=spec.tmp_size,
        home_size=spec.home_size,
        variables=spec.env,
        setup=spec.setup if setup is None else setup,
        setup_seconds=spec.setup_seconds,
        discard=spec.discard,
        max_entries=max_entries,
    )


def digest_of(root: Path) -> dict[str, str]:
    """Every path under `root` with its type, mode and a hash of its content."""
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[relative] = f"link {os.readlink(path)}"
        elif path.is_file():
            mode = stat.S_IMODE(path.stat().st_mode)
            found[relative] = f"{mode:o} {hashlib.sha256(path.read_bytes()).hexdigest()}"
        else:
            found[relative] = "dir"
    return found
