import shutil
from pathlib import Path

import pytest

from relay_controller import sandbox_tree
from relay_controller.sandbox_tree import Limits, RefusedError

DISCARD = ("**/node_modules/**",)
LIMITS = Limits(max_bytes=1 << 20, max_entries=100)


def staged(tmp_path: Path, with_modules: bool) -> tuple[Path, Path]:
    tree, copy = tmp_path / "tree", tmp_path / "copy"
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "index.ts").write_text("export {};\n")
    if with_modules:
        (tree / "pkg" / "node_modules" / "dep").mkdir(parents=True)
        (tree / "pkg" / "node_modules" / "dep" / "index.js").write_text("old\n")
    sandbox_tree.stage(tree, copy)
    shutil.rmtree(copy / "pkg")
    (copy / "pkg").write_text("now a file\n")
    return tree, copy


def test_replacing_a_directory_that_holds_a_discarded_path_is_refused_with_a_plain_line(
    tmp_path: Path,
) -> None:
    tree, copy = staged(tmp_path, with_modules=True)
    with pytest.raises(
        RefusedError, match=r"^pkg replaces a directory that holds paths the sandbox discards$"
    ):
        sandbox_tree.merge(tree, copy, LIMITS, DISCARD)
    assert (tree / "pkg" / "index.ts").read_text() == "export {};\n"
    assert (tree / "pkg" / "node_modules" / "dep" / "index.js").read_text() == "old\n"


def test_replacing_a_directory_with_nothing_discarded_in_it_still_works(tmp_path: Path) -> None:
    tree, copy = staged(tmp_path, with_modules=False)
    sandbox_tree.merge(tree, copy, LIMITS, DISCARD)
    assert (tree / "pkg").read_text() == "now a file\n"


def test_without_discard_paths_the_same_replacement_goes_through(tmp_path: Path) -> None:
    tree, copy = staged(tmp_path, with_modules=True)
    sandbox_tree.merge(tree, copy, LIMITS)
    assert (tree / "pkg").read_text() == "now a file\n"
