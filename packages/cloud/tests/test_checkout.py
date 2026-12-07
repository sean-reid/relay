from pathlib import Path

import pytest

from relay_cloud import checkout
from relay_cloud.errors import CloudError
from repo_fixture import Repo, isolated_git


def test_a_clean_checkout_passes_and_an_edited_tracked_file_does_not(tmp_path: Path) -> None:
    with isolated_git(tmp_path / "git-home"):
        (tmp_path / "git-home").mkdir()
        repo = Repo(tmp_path / "work")
        repo.root.mkdir()
        repo.git("init", "--quiet")
        repo.write("infra/main.tf", "a\n")
        repo.commit("first")
        checkout.require_clean(repo.root)
        repo.write("scratch.txt", "untracked files do not count\n")
        checkout.require_clean(repo.root)
        repo.write("infra/main.tf", "b\n")
        with pytest.raises(CloudError, match="uncommitted changes to tracked files"):
            checkout.require_clean(repo.root)


def test_a_directory_that_is_not_a_checkout_is_named(tmp_path: Path) -> None:
    with pytest.raises(CloudError, match="not a git checkout"):
        checkout.require_clean(tmp_path)
