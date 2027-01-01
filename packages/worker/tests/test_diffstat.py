"""The diffstat of a staged copy of a tree, as the worker measures it while a session writes."""

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from relay_controller import sandbox_tree
from relay_domain.progress import MAX_PATHS, ChangedPath, Diffstat
from relay_worker.diffstat import Diffstats

LINES = "".join(f"line {number}\n" for number in range(20))


def git(where: Path, *args: str) -> None:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    subprocess.run(["git", "-C", str(where), *identity, *args], check=True, capture_output=True)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "src/app.py").write_text(LINES)
    (tree / "src/old.py").write_text(LINES.replace("line", "row"))
    (tree / "gone.txt").write_text("one\ntwo\n")
    (tree / "logo.bin").write_bytes(b"\0\1\2")
    (tree / ".gitignore").write_text("*.cache\n")
    git(tree, "init", "--quiet")
    git(tree, "add", "--all")
    git(tree, "commit", "--quiet", "-m", "base")
    return tree


@pytest.fixture
def copy(tree: Path, tmp_path: Path) -> Path:
    copy = tmp_path / "copy"
    sandbox_tree.stage(tree, copy)
    return copy


@pytest.fixture
def stats(tree: Path) -> Iterator[Diffstats]:
    found = Diffstats(tree, time_limit=30)
    yield found
    found.close()


def paths(found: Diffstat) -> dict[str, tuple[int | None, int | None]]:
    return {each.path: (each.added, each.removed) for each in found.paths}


def test_an_untouched_copy_has_no_changes(stats: Diffstats, copy: Path) -> None:
    assert stats.measure(copy) == Diffstat(files=0, added=0, removed=0)


def test_added_modified_deleted_renamed_and_binary_files(stats: Diffstats, copy: Path) -> None:
    (copy / "src/app.py").write_text(LINES.replace("line 3\n", "three\nand more\n"))
    (copy / "src/old.py").rename(copy / "src/new_name.py")
    (copy / "gone.txt").unlink()
    (copy / "logo.bin").write_bytes(b"\0\\9\\9\\9")
    (copy / "src/added.py").write_text("a\nb\nc\n")
    (copy / "build.cache").write_text("ignored\n")
    found = stats.measure(copy)
    assert found is not None
    assert (found.files, found.added, found.removed) == (5, 5, 3)
    assert paths(found) == {
        "src/added.py": (3, 0),
        "src/app.py": (2, 1),
        "gone.txt": (0, 2),
        "logo.bin": (None, None),
        "src/new_name.py": (0, 0),
    }
    assert found.paths[0] == ChangedPath(path="src/added.py", added=3, removed=0)


def test_a_change_between_two_measures_shows_in_the_second(stats: Diffstats, copy: Path) -> None:
    (copy / "later.txt").write_text("a\n")
    first = stats.measure(copy)
    (copy / "later.txt").unlink()
    (copy / "gone.txt").write_text("one\n")
    second = stats.measure(copy)
    assert first is not None
    assert (first.files, first.added, first.removed) == (1, 1, 0)
    assert second is not None
    assert (second.files, second.added, second.removed) == (1, 0, 1)


def test_only_a_few_paths_are_named_and_the_totals_count_every_file(
    stats: Diffstats, copy: Path
) -> None:
    for number in range(MAX_PATHS + 7):
        (copy / f"f{number:02}.txt").write_text("x\n" * (number + 1))
    found = stats.measure(copy)
    assert found is not None
    assert (found.files, found.added) == (12, sum(range(1, 13)))
    assert [each.path for each in found.paths] == [f"f{n:02}.txt" for n in (11, 10, 9, 8, 7)]


def test_a_discarded_directory_is_not_counted(stats: Diffstats, copy: Path) -> None:
    (copy / "web/node_modules/dep").mkdir(parents=True)
    (copy / "web/node_modules/dep/index.js").write_text("x\n")
    found = stats.measure(copy, discard=("**/node_modules/**",))
    assert found is not None
    assert found.files == 0


def test_a_long_path_keeps_its_end_and_a_token_in_one_is_removed(
    stats: Diffstats, copy: Path
) -> None:
    deep = copy / ("d" * 60) / ("e" * 60)
    deep.mkdir(parents=True)
    (deep / "module.py").write_text("x\ny\n")
    (copy / f"ghp_{'a1' * 18}.txt").write_text("x\n")
    found = stats.measure(copy)
    assert found is not None
    long, token = (each.path for each in found.paths)
    assert long.startswith("…")
    assert long.endswith("/module.py")
    assert len(long.encode()) <= 100
    assert token == "[redacted].txt"


def test_a_measure_over_its_time_limit_answers_nothing(tree: Path, copy: Path) -> None:
    for number in range(2000):
        (copy / f"f{number}.txt").write_text("x\n")
    slow = Diffstats(tree, time_limit=0.02)
    try:
        assert slow.measure(copy) is None
    finally:
        slow.close()


def test_a_directory_that_is_not_a_repository_answers_nothing(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    assert Diffstats(tmp_path / "plain").measure(tmp_path / "plain") is None


def test_a_copy_that_is_gone_answers_nothing(stats: Diffstats, tmp_path: Path) -> None:
    assert stats.measure(tmp_path / "gone") is None


def hostile(inner: Path, hook: Path) -> None:
    """A repository whose configuration runs `hook` for any git that looks inside it."""
    (inner / ".gitattributes").write_text("* filter=x\n")
    (inner / "a").write_text("a\n")
    git(inner, "init", "--quiet")
    for setting in ("core.fsmonitor", "filter.x.clean"):
        git(inner, "config", setting, str(hook))


def test_a_repository_made_inside_a_submodule_is_never_looked_into(
    tree: Path, tmp_path: Path
) -> None:
    ran = tmp_path / "ran"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
    hook.chmod(0o755)
    commit = subprocess.run(
        ["git", "-C", str(tree), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    git(tree, "update-index", "--add", "--cacheinfo", f"160000,{commit},vendor/lib")
    git(tree, "commit", "--quiet", "-m", "submodule")
    (tree / "vendor/lib").mkdir(parents=True)
    copy = tmp_path / "with-submodule"
    sandbox_tree.stage(tree, copy)
    (copy / "vendor/lib").mkdir(parents=True, exist_ok=True)
    hostile(copy / "vendor/lib", hook)
    (copy / "added.txt").write_text("a\n")
    stats = Diffstats(tree, time_limit=30)
    try:
        found = stats.measure(copy)
        assert stats.measure(copy) == found
    finally:
        stats.close()
    assert not ran.exists()
    assert found == Diffstat(
        files=1, added=1, removed=0, paths=(ChangedPath(path="added.txt", added=1, removed=0),)
    )


def test_what_the_session_writes_runs_nothing_and_stores_nothing(
    tree: Path, stats: Diffstats, copy: Path, tmp_path: Path
) -> None:
    ran = tmp_path / "ran"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
    hook.chmod(0o755)
    (copy / ".gitattributes").write_text("* filter=x diff=x\n")
    inner = copy / "inner"
    inner.mkdir()
    git(inner, "init", "--quiet")
    (inner / "a").write_text("a\n")
    git(inner, "add", "a")
    git(inner, "commit", "--quiet", "-m", "a")
    for setting in ("core.fsmonitor", "filter.x.clean", "diff.x.textconv", "diff.external"):
        git(inner, "config", setting, str(hook))
    (inner / "a").write_text("b\n")
    objects = sorted((tree / ".git/objects").rglob("*"))
    index = (tree / ".git/index").read_bytes()
    stats.measure(copy)
    stats.measure(copy)
    assert not ran.exists()
    assert sorted((tree / ".git/objects").rglob("*")) == objects
    assert (tree / ".git/index").read_bytes() == index
