"""agentctl review checks that the target branch is on origin, against a real bare repository."""

import json
import subprocess
from pathlib import Path

import pytest
from test_review import agentctl, make, prepare, slice_repo

from relay_cli import repository
from repo_fixture import Repo


def serve_origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo: Repo) -> Path:
    """A bare repository that answers the checkout's origin URL over git's own protocol."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(bare)], check=True)
    shim = tmp_path / "ssh-shim"
    shim.write_text(f'#!/bin/sh\nexec git upload-pack "{bare}"\n')
    shim.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(shim))
    return bare


def review(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, push: bool
) -> tuple[int, str]:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    bare = serve_origin(tmp_path, monkeypatch, repo)
    if push:
        repo.git("push", "--quiet", str(bare), "main")
    return agentctl("review", str(out), "--repo", str(repo.root))


def test_a_target_branch_on_origin_is_clean(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output = review(repo, tmp_path, monkeypatch, push=True)
    assert code == 0, output
    assert "PROBLEMS" not in output
    assert "could not check" not in output


def test_a_target_branch_missing_from_origin_is_a_problem(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output = review(repo, tmp_path, monkeypatch, push=False)
    assert code == 1, output
    assert "PROBLEMS" in output
    assert (
        "target branch main is not on origin, so the run's pull request would have nowhere to go"
        in output
    )


def test_the_missing_branch_is_in_the_json(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    serve_origin(tmp_path, monkeypatch, repo)
    code, output = agentctl("review", str(out), "--repo", str(repo.root), "--json")
    data = json.loads(output)
    assert code == 1
    assert data["status"] == "no_target_branch"
    assert data["settle"] == ["push_branch"]


def test_an_origin_that_cannot_be_asked_is_a_warning(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    code, output = agentctl("review", str(out), "--repo", str(repo.root))
    assert code == 0, output
    assert "PROBLEMS" not in output
    assert "could not check that target branch main is on origin" in output


def test_a_branch_that_only_matches_by_path_tail_is_missing(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    bare = serve_origin(tmp_path, monkeypatch, repo)
    repo.git("push", "--quiet", str(bare), "main:refs/heads/release/main")
    code, output = agentctl("review", str(out), "--repo", str(repo.root))
    assert code == 1, output
    assert "target branch main is not on origin" in output


def test_an_origin_that_never_answers_is_a_warning(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    shim = tmp_path / "slow-ssh"
    shim.write_text("#!/bin/sh\nexec sleep 30\n")
    shim.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(shim))
    monkeypatch.setattr(repository, "LS_REMOTE_SECONDS", 0.5)
    code, output = agentctl("review", str(out), "--repo", str(repo.root))
    assert code == 0, output
    assert (
        "could not check that target branch main is on origin (no answer in 0.5 seconds)" in output
    )


def test_without_repo_the_branch_is_reported_unchecked(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    code, output = agentctl("review", str(out))
    assert code == 0, output
    assert "target branch main was not checked on origin: no --repo was given" in output
