from dataclasses import replace
from pathlib import Path

from relay_controller.container import DockerSandbox
from relay_controller.deps_python import PYTHON
from relay_controller.deps_types import Installed


def path_of(sandbox: DockerSandbox) -> str:
    return sandbox._env({}, {})["PATH"]


def test_an_install_without_program_directories_adds_nothing_to_path(tmp_path: Path) -> None:
    plain = DockerSandbox("image:x")
    bare = replace(PYTHON, path_dirs=(), variables={})
    assert path_of(plain.with_dependencies(Installed(bare, "k", "d", 1, tmp_path, "i"))) == path_of(
        plain
    )
    assert not path_of(plain).startswith(":")


def test_program_directories_come_first_in_order(tmp_path: Path) -> None:
    two = replace(PYTHON, path_dirs=("bin", "sbin"))
    found = path_of(
        DockerSandbox("image:x").with_dependencies(Installed(two, "k", "d", 1, tmp_path, "i"))
    )
    assert found.startswith(f"{PYTHON.mount}/bin:{PYTHON.mount}/sbin:/")
