"""Trees made from text, and the list a check is expected to run over them."""

from collections.abc import Collection, Mapping
from pathlib import Path

from check_support import definition

from relay_controller.expected_tests import expected_tests

PROTECT_ALL = ("**",)


def tree_of(root: Path, files: Mapping[str, str]) -> Path:
    tree = root / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    for path, text in files.items():
        target = tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return tree


def listed(
    root: Path,
    files: Mapping[str, str],
    argv: tuple[str, ...],
    environment: str,
    protected: tuple[str, ...] = PROTECT_ALL,
    landed: Collection[str] = (),
) -> list[str] | None:
    """`group::name` for each expected test, or None when no list is made."""
    check = definition(*argv, environment=environment, protected_paths=protected)
    found = expected_tests(check, tree_of(root, files), landed)
    return None if found is None else [f"{item.group}::{item.name}" for item in found]
