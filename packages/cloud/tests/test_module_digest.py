import hashlib
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from relay_cloud import module_digest
from relay_cloud.checkout import find
from relay_cloud.errors import CloudError
from repo_fixture import Repo, isolated_git

BASE = {"main.tf": b"a\n", "outputs.tf": b"b\n"}


def expected(files: dict[str, bytes]) -> str:
    lines = [f"{n} {hashlib.sha256(files[n]).hexdigest()}" for n in sorted(files)]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Repo]:
    with isolated_git(tmp_path / "git-home"):
        (tmp_path / "git-home").mkdir()
        made = Repo(tmp_path / "work")
        made.root.mkdir()
        made.git("init", "--quiet")
        for name, body in BASE.items():
            made.write(f"infra/relay/{name}", body)
        made.commit("first")
        yield made


def test_it_hashes_the_files_of_the_commit_the_way_the_module_does(repo: Repo) -> None:
    assert module_digest.of(repo.root, {}) == expected(BASE)


def test_a_hidden_file_a_subfolder_an_untracked_file_and_an_empty_folder_change_nothing(
    repo: Repo,
) -> None:
    repo.write("infra/relay/.hidden", "x")
    repo.write("infra/relay/sub/deep.tf", "x")
    repo.commit("more")
    repo.write("infra/relay/untracked.tf", "x")
    repo.git("rm", "--cached", "--quiet", "infra/relay/.hidden")
    (repo.root / "infra" / "relay" / "empty").mkdir()
    assert module_digest.of(repo.root, {}) == expected(BASE)


def test_an_edit_that_is_not_committed_is_not_in_the_digest(repo: Repo) -> None:
    repo.write("infra/relay/main.tf", "changed\n")
    assert module_digest.of(repo.root, {}) == expected(BASE)


def test_a_committed_change_is_in_it(repo: Repo) -> None:
    repo.write("infra/relay/main.tf", "changed\n")
    repo.commit("edit")
    assert module_digest.of(repo.root, {}) == expected({**BASE, "main.tf": b"changed\n"})


def test_a_folder_that_is_not_a_repository_is_a_sentence(tmp_path: Path) -> None:
    with pytest.raises(CloudError, match="couldn't read infra/relay"):
        module_digest.of(tmp_path, {})


def test_the_module_holds_only_regular_files_at_its_top_level() -> None:
    root = find().root
    listing = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "HEAD", "infra/relay/"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert listing
    for line in listing:
        mode, kind, _ = line.split("\t")[0].split(" ")
        assert kind == "blob", line
        assert mode in {"100644", "100755"}, line
