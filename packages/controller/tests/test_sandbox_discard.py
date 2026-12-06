import os
import shutil
from pathlib import Path

import pytest

from relay_controller import sandbox_tree
from relay_controller.sandbox_tree import Limits, RefusedError

DISCARD = ("**/node_modules/**",)


@pytest.mark.parametrize(
    ("relative", "gone"),
    [
        ("node_modules", True),
        ("node_modules/zod/index.js", True),
        ("packages/a/node_modules", True),
        ("packages/a/node_modules/.bin/vitest", True),
        ("Node_Modules/x", True),
        ("src/node_modules_old/x.js", False),
        ("src/my_node_modules", False),
        ("node_modules.txt", False),
        ("src/index.ts", False),
    ],
)
def test_a_directory_is_discarded_with_what_is_under_it(relative: str, gone: bool) -> None:
    assert sandbox_tree.discarded(DISCARD, relative) is gone


def staged(tmp_path: Path) -> tuple[Path, Path]:
    tree, copy = tmp_path / "tree", tmp_path / "copy"
    (tree / "src").mkdir(parents=True)
    (tree / "src" / "a.ts").write_text("export const a = 1;\n")
    sandbox_tree.stage(tree, copy)
    return tree, copy


def install(copy: Path, files: int = 300, hard: bool = True) -> None:
    for place in (copy / "node_modules", copy / "packages" / "a" / "node_modules"):
        (place / ".bin").mkdir(parents=True)
        for number in range(files):
            (place / f"f{number}.js").write_text("x" * 100)
        (place / ".bin" / "tool").symlink_to("../f0.js")
        if hard:
            os.link(place / "f1.js", place / "hard.js")


def test_what_a_sandbox_installed_in_node_modules_is_not_merged_checked_or_counted(
    tmp_path: Path,
) -> None:
    tree, copy = staged(tmp_path)
    install(copy)
    (copy / "src" / "a.ts").write_text("export const a = 2;\n")
    sandbox_tree.merge(tree, copy, Limits(max_bytes=1 << 20, max_entries=10), DISCARD)
    assert (tree / "src" / "a.ts").read_text() == "export const a = 2;\n"
    assert sorted(path.name for path in tree.iterdir()) == ["packages", "src"]
    assert list((tree / "packages" / "a").iterdir()) == []


def test_without_the_discard_the_same_copy_is_refused_for_its_new_symlink(
    tmp_path: Path,
) -> None:
    tree, copy = staged(tmp_path)
    install(copy, files=3, hard=False)
    with pytest.raises(RefusedError, match=r"node_modules/\.bin/tool is a new or changed symlink"):
        sandbox_tree.merge(tree, copy, Limits(max_bytes=1 << 20, max_entries=1000))
    assert not (tree / "node_modules").exists()


def test_the_limits_count_what_is_outside_the_discarded_paths_only(tmp_path: Path) -> None:
    tree, copy = staged(tmp_path)
    install(copy)
    for number in range(11):
        (copy / "src" / f"n{number}.ts").write_text("x")
    with pytest.raises(RefusedError, match="the copy holds more than 10 entries"):
        sandbox_tree.merge(tree, copy, Limits(max_bytes=1 << 20, max_entries=10), DISCARD)
    assert sorted(path.name for path in (tree / "src").iterdir()) == ["a.ts"]


def test_a_committed_node_modules_is_left_alone_whatever_the_copy_does_to_it(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    (tree / "node_modules" / "kept").mkdir(parents=True)
    (tree / "node_modules" / "kept" / "index.js").write_text("old\n")
    copy = tmp_path / "copy"
    sandbox_tree.stage(tree, copy)
    shutil.rmtree(copy / "node_modules")
    (copy / "node_modules").symlink_to("/etc")
    sandbox_tree.merge(tree, copy, Limits(max_bytes=1 << 20, max_entries=10), DISCARD)
    assert (tree / "node_modules" / "kept" / "index.js").read_text() == "old\n"
