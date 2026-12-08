"""The base and the move commit are found in the history a checkout has, as a branch with several
commits and as the single commit a squash merge makes of it."""

import subprocess
from pathlib import Path

import pytest
from plan_base import base_commit, move_commit

from repo_fixture import Repo, isolated_git

OLD = "resource old\n"


def old_layout(repo: Repo) -> str:
    repo.write("infra/platform/api.tf", OLD)
    repo.write("infra/platform/versions.tf", "root\n")
    return repo.commit("the layout before")


def move_in_steps(repo: Repo) -> str:
    """The branch: a rename, then the module and its moves, then a change to the module."""
    (repo.root / "infra" / "relay").mkdir(parents=True, exist_ok=True)
    repo.git("mv", "infra/platform/api.tf", "infra/relay/api.tf")
    repo.write("infra/relay/versions.tf", "module\n")
    repo.commit("move the resources")
    repo.write("infra/platform/moved.tf", "moved\n")
    moved = repo.commit("make it a module")
    repo.write("infra/relay/versions.tf", "module, changed\n")
    repo.commit("a later change")
    return moved


def squash_of(repo: Repo, before: str, message: str) -> None:
    """One commit on `before` holding the tree of the branch's tip."""
    tree = repo.git("rev-parse", "HEAD^{tree}")
    made = repo.git("commit-tree", tree, "-p", before, "-m", message)
    repo.git("reset", "--hard", made)


def test_the_base_is_the_commit_before_the_move_on_a_branch(tmp_path: Path) -> None:
    with isolated_git(tmp_path / "home"):
        repo = Repo(tmp_path / "work")
        repo.root.mkdir()
        repo.git("init", "--quiet")
        before = old_layout(repo)
        moved = move_in_steps(repo)
        assert base_commit(repo.root) == before
        assert move_commit(repo.root) == moved


def test_the_same_base_is_found_after_the_branch_is_squashed_onto_main_and_more_lands(
    tmp_path: Path,
) -> None:
    with isolated_git(tmp_path / "home"):
        repo = Repo(tmp_path / "work")
        repo.root.mkdir()
        repo.git("init", "--quiet")
        before = old_layout(repo)
        move_in_steps(repo)
        squash_of(repo, before, "feat: the module")
        squashed = repo.git("rev-parse", "HEAD")
        repo.write("infra/relay/versions.tf", "module, changed again\n")
        repo.write("README.md", "later\n")
        repo.commit("something else on main")
        assert base_commit(repo.root) == before
        assert move_commit(repo.root) == squashed
        shown = subprocess.run(
            [
                "git",
                "-C",
                str(repo.root),
                "show",
                f"{base_commit(repo.root)}:infra/platform/api.tf",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert shown == OLD


def test_a_history_with_no_such_commit_fails_instead_of_comparing_with_nothing(
    tmp_path: Path,
) -> None:
    with isolated_git(tmp_path / "home"):
        repo = Repo(tmp_path / "work")
        repo.root.mkdir()
        repo.git("init", "--quiet")
        old_layout(repo)
        with pytest.raises(pytest.fail.Exception, match="no commit"):
            base_commit(repo.root)
        with pytest.raises(pytest.fail.Exception, match="no commit"):
            move_commit(repo.root)


def test_a_clone_too_short_to_hold_the_parent_fails_and_says_to_fetch_more(
    tmp_path: Path,
) -> None:
    with isolated_git(tmp_path / "home"):
        repo = Repo(tmp_path / "work")
        repo.root.mkdir()
        repo.git("init", "--quiet")
        old_layout(repo)
        move_in_steps(repo)
        shallow = tmp_path / "shallow"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", f"file://{repo.root}", str(shallow)], check=True
        )
        with pytest.raises(pytest.fail.Exception, match="fetch the full history"):
            base_commit(shallow)
