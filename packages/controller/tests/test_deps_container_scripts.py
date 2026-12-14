"""The scripts copied into a fetch or install container run with the standard library alone."""

import ast
import sys
from pathlib import Path

import pytest

from relay_controller import deps_crates, deps_go_fetch, deps_node_run, deps_tofu_fetch
from relay_domain.dependency_files import GO_MODULE

SCRIPTS = [deps_go_fetch, deps_crates, deps_node_run, deps_tofu_fetch]


def imported(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add("." if node.level else (node.module or "").split(".")[0])
    return names


@pytest.mark.parametrize("module", SCRIPTS, ids=lambda m: m.__name__)
def test_a_container_script_imports_only_the_standard_library(module: object) -> None:
    path = Path(module.__file__)  # type: ignore[attr-defined]
    assert imported(path) <= set(sys.stdlib_module_names) | {"__future__"}


def test_the_fetch_script_and_init_agree_on_what_a_go_module_path_is() -> None:
    assert deps_go_fetch.MODULE.pattern == GO_MODULE.pattern
