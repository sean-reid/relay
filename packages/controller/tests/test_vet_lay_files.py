"""`lay_files` writes only inside the tree it is given, whatever the tree holds."""

import os
from pathlib import Path

import pytest

from relay_controller.vet_diffs import lay_files
from relay_controller.workspace import _safe


def test_a_symlinked_directory_is_replaced_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("kept")
    tree = tmp_path / "tree"
    tree.mkdir()
    os.symlink(outside, tree / "tests")
    lay_files({"tests/x.py": (b"new", "100644")})(tree)
    assert sorted(path.name for path in outside.iterdir()) == ["sentinel"]
    assert not (tree / "tests").is_symlink()
    assert (tree / "tests" / "x.py").read_bytes() == b"new"


def test_a_symlinked_file_is_replaced_not_written_through(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("kept")
    tree = tmp_path / "tree"
    tree.mkdir()
    os.symlink(outside, tree / "x.py")
    lay_files({"x.py": (b"new", "100755")})(tree)
    assert outside.read_text() == "kept"
    assert not (tree / "x.py").is_symlink()
    assert (tree / "x.py").read_bytes() == b"new"


def test_removing_through_a_symlinked_directory_removes_nothing_outside(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.py").write_text("kept")
    tree = tmp_path / "tree"
    tree.mkdir()
    os.symlink(outside, tree / "tests")
    lay_files({"tests/x.py": (None, "100644")})(tree)
    assert (outside / "x.py").read_text() == "kept"


@pytest.mark.parametrize(
    "path", ["../escape.py", "a/../../escape.py", ".git/config", "/abs.py", ""]
)
def test_a_path_that_leaves_the_tree_or_enters_git_is_refused(tmp_path: Path, path: str) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    with pytest.raises(ValueError, match="not a path a tree may hold"):
        lay_files({path: (b"x", "100644")})(tree)
    assert not (tmp_path / "escape.py").exists()


@pytest.mark.parametrize("path", [".GIT/config", ".Git/hooks/x", "a/.gIt/config"])
def test_the_git_directory_is_refused_in_any_case(tmp_path: Path, path: str) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    with pytest.raises(ValueError, match="not a path a tree may hold"):
        lay_files({path: (b"x", "100644")})(tree)
    with pytest.raises(ValueError, match="not a path a tree may hold"):
        _safe(tree, path)
