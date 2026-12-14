"""The repository files a test file can reach through imports and conftest.py files."""

import ast
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def roots() -> list[Path]:
    """Where an import name can start: each package's src and each pytest pythonpath entry."""
    pytest_options = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["tool"]["pytest"]
    declared = [ROOT / entry for entry in pytest_options["ini_options"]["pythonpath"]]
    return [*sorted(ROOT.glob("packages/*/src")), *declared]


def module_file(name: str, search: list[Path]) -> Path | None:
    parts = name.split(".")
    for base in search:
        for candidate in (
            base.joinpath(*parts).with_suffix(".py"),
            base.joinpath(*parts, "__init__.py"),
        ):
            if candidate.is_file():
                return candidate
    return None


def imported(path: Path, search: list[Path]) -> set[Path]:
    found: set[Path] = set()
    for node in ast.walk(ast.parse(path.read_text("utf-8"))):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names = [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
        for name in names:
            if file := module_file(name, search):
                found.add(file)
    return found


def conftests(path: Path) -> list[Path]:
    return [
        file
        for parent in path.parents
        if ROOT in (parent, *parent.parents) and (file := parent / "conftest.py").is_file()
    ]


def reach(tests: list[Path]) -> set[Path]:
    """Every file under ROOT the tests import, directly or not, with their conftest.py files."""
    search = roots()
    seen: set[Path] = set()
    todo = [*tests, *(c for test in tests for c in conftests(test))]
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        todo.extend(imported(path, search))
    return seen
