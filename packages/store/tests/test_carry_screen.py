"""The decision about a carried commit does not depend on removing the scratch repository."""

import shutil
import subprocess
from pathlib import Path

import pytest

from relay_store.carry_screen import screen


def test_a_scratch_directory_that_cannot_be_removed_does_not_change_the_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "source"
    env = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "a",
        "GIT_AUTHOR_EMAIL": "a@example.invalid",
        "GIT_COMMITTER_NAME": "a",
        "GIT_COMMITTER_EMAIL": "a@example.invalid",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    }

    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(work), *args], capture_output=True, text=True, check=True, env=env
        )
        return done.stdout.strip()

    work.mkdir()
    git("init", "--quiet")
    (work / "a.txt").write_text("a\n")
    git("add", "a.txt")
    git("commit", "--quiet", "-m", "one")
    commit = git("rev-parse", "HEAD")
    bundle = tmp_path / "source.bundle"
    git("bundle", "create", str(bundle), "HEAD")

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError(39, "Directory not empty")

    monkeypatch.setattr(shutil, "rmtree", refuse)

    assert screen(bundle, commit, [], None, []) == {}  # type: ignore[arg-type]
    assert screen(bundle, "f" * 40, [], None, []) == {}  # type: ignore[arg-type]
