"""A copy of the tree built to make the measure run something, read something or hang."""

import os
import subprocess
import time
from pathlib import Path

import pytest

from relay_controller import sandbox_tree
from relay_worker.diffstat import Diffstats

OUTSIDE = "only-outside-the-tree\n" * 7
LIMIT = 10.0
HOOKS = ("pre-commit", "post-index-change", "post-checkout", "fsmonitor-watchman")


def git(where: Path, *args: str) -> None:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    subprocess.run(["git", "-C", str(where), *identity, *args], check=True, capture_output=True)


class Traps:
    """Programs that leave a marker when run, and the settings that name them."""

    def __init__(self, root: Path) -> None:
        self.markers = root / "markers"
        self.programs = root / "programs"
        self.markers.mkdir()
        self.programs.mkdir()

    def program(self, name: str, directory: Path | None = None) -> Path:
        path = (directory or self.programs) / name
        path.write_text(f"#!/bin/sh\ntouch '{self.markers / name}'\ncat 2>/dev/null\n")
        path.chmod(0o755)
        return path

    def config(self, hooks: Path) -> str:
        hooks.mkdir(parents=True, exist_ok=True)
        for hook in HOOKS:
            self.program(hook, hooks)
        return (
            f"[core]\n\tfsmonitor = {self.program('fsmonitor')}\n\thooksPath = {hooks}\n"
            f"\tattributesFile = {hooks.parent / 'attributes'}\n"
            f'[filter "x"]\n\tclean = {self.program("clean")}\n'
            f"\tsmudge = {self.program('smudge')}\n\tprocess = {self.program('process')}\n"
            f"[diff]\n\texternal = {self.program('external')}\n"
            f'[diff "x"]\n\ttextconv = {self.program("textconv")}\n'
            f"\tcommand = {self.program('command')}\n"
        )

    def repository(self, at: Path) -> None:
        git(at, "init", "--quiet")
        git_dir = at / ".git"
        config = git_dir / "config"
        config.write_text(config.read_text() + self.config(git_dir / "traps"))


@pytest.fixture
def traps(tmp_path: Path) -> Traps:
    return Traps(tmp_path)


def test_a_hostile_copy_runs_nothing_reads_nothing_outside_and_returns_in_time(
    traps: Traps, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "src/app.py").write_text("one\ntwo\n")
    (tree / "plain.txt").write_text("plain\n")
    git(tree, "init", "--quiet")
    git(tree, "add", "--all")
    # A submodule has the measure write an index in the host's own tree, which a hook hears of.
    git(tree, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    git(tree, "commit", "--quiet", "-m", "base")
    traps.program("post-index-change", tree / ".git/hooks")
    outside = tmp_path / "outside.txt"
    outside.write_text(OUTSIDE)
    copy = tmp_path / "copy"
    sandbox_tree.stage(tree, copy)

    (copy / "src/app.py").write_text("one\nTWO\nthree\n")
    traps.repository(copy)
    (copy / ".gitattributes").write_text("* filter=x diff=x text eol=crlf\n")
    nested = copy / "vendor/lib"
    nested.mkdir(parents=True)
    (nested / "a").write_text("a\n")
    traps.repository(nested)
    (copy / ".gitmodules").write_text('[submodule "lib"]\n\tpath = vendor/lib\n\turl = ./x\n')
    linked = copy / "linked"
    linked.mkdir()
    (linked / "b").write_text("b\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    git(elsewhere, "init", "--quiet", "--bare")
    config = elsewhere / "config"
    config.write_text(config.read_text() + traps.config(elsewhere / "traps"))
    (linked / ".git").write_text(f"gitdir: {elsewhere}\n")
    (copy / "link").symlink_to(outside)
    os.mkfifo(copy / "pipe")

    # The same settings where git would find them if the measure let it look.
    home = tmp_path / "home"
    (home / ".config/git").mkdir(parents=True)
    (home / ".gitconfig").write_text(traps.config(home / "hooks"))
    (home / ".config/git/attributes").write_text("* filter=x diff=x\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))

    stats = Diffstats(tree, time_limit=LIMIT)
    try:
        started = time.monotonic()
        found = stats.measure(copy)
        assert time.monotonic() - started < LIMIT
        # A tracked file that turns into a pipe may cost the measure, never the time limit.
        (copy / "plain.txt").unlink()
        os.mkfifo(copy / "plain.txt")
        started = time.monotonic()
        again = stats.measure(copy)
        assert time.monotonic() - started < LIMIT + 1
    finally:
        stats.close()

    assert sorted(path.name for path in traps.markers.iterdir()) == []
    assert "only-outside" not in repr((found, again))
    assert found is not None
    named = {each.path: each.added for each in found.paths}
    assert named["src/app.py"] == 2
    # A link is counted as its target's name, one line, and never followed.
    assert named["link"] == 1
