import stat
import subprocess
from pathlib import Path

import pytest

from relay_publish.publish import PublishError, RefusedError, _push
from relay_publish.refusals import refused_push
from relay_publish.scrub import MAX_SENTENCE, sentence
from repo_fixture import Repo

WORKFLOW = ".github/workflows/ci.yml"
SECRET = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def _repo(tmp_path: Path) -> Repo:
    repo = Repo(tmp_path / "work")
    repo.root.mkdir()
    repo.git("init", "--quiet")
    repo.write("README.md", "demo\n")
    repo.commit("base")
    return repo


def _remote(tmp_path: Path, printing: str) -> Path:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(bare)], check=True)
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\ncat >&2 <<'TEXT'\n{printing}\nTEXT\nexit 1\n")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
    return bare


GITHUB_TEXTS = {
    "the workflow permission": (
        "refusing to allow a GitHub App to create or update workflow "
        f"`{WORKFLOW}` without `workflows` permission"
    ),
    "a protected branch": (
        "error: GH006: Protected branch update failed for refs/heads/relay/run-x.\n"
        "error: Changes must be made through a pull request."
    ),
    "a rule": (
        "error: GH013: Repository rule violations found for refs/heads/relay/run-x.\n"
        "- Cannot update this protected ref."
    ),
    "push protection": (
        "error: GH013: Repository rule violations found for refs/heads/relay/run-x.\n"
        "- GITHUB PUSH PROTECTION\n"
        "  Resolve the following violations before pushing again\n"
        "  - Push cannot contain secrets\n"
        "    -- GitHub Personal Access Token --\n"
        f"    {SECRET}\n"
        "    locations:\n      - commit: 8728dbe67\n        path: README.md:4\n"
        f"    (?) https://github.com/OWNER/REPO/security/secret-scanning/unblock-secret/{SECRET}"
    ),
    "a large file": (
        "error: File big.bin is 123.00 MB; this exceeds GitHub's file size limit of 100.00 MB\n"
        "error: GH001: Large files detected. You may want to try Git Large File Storage"
    ),
    "no write access": "Write access to repository not granted.",
    "no write access for a user": "Permission to OWNER/REPO.git denied to someone.",
}


@pytest.mark.parametrize("printing", GITHUB_TEXTS.values(), ids=GITHUB_TEXTS.keys())
def test_a_push_github_refuses_for_good_is_refused_in_one_plain_sentence(
    tmp_path: Path, printing: str
) -> None:
    repo = _repo(tmp_path)
    head = repo.git("rev-parse", "HEAD")
    bare = _remote(tmp_path, printing)
    with pytest.raises(RefusedError) as raised:
        _push(repo.root, str(bare), head, "relay/run-x", None)
    said = sentence(raised.value)
    assert len(said) <= MAX_SENTENCE
    assert said.endswith(".")
    for hidden in (SECRET, str(tmp_path), "pre-receive", "remote:", "8728dbe67"):
        assert hidden not in said


def test_the_sentences_differ_by_cause() -> None:
    said = {refused_push(text) for text in GITHUB_TEXTS.values()}
    assert None not in said
    assert len(said) == 6


def test_the_workflow_sentence_names_the_file_and_both_ways_out() -> None:
    said = refused_push(GITHUB_TEXTS["the workflow permission"])
    assert said is not None
    assert WORKFLOW in said
    assert "your own account" in said
    assert "workflows permission" in said


@pytest.mark.parametrize("credential", ["an OAuth App", "a personal access token"])
def test_a_workflow_refused_to_the_owners_own_credential_does_not_blame_the_app(
    credential: str,
) -> None:
    said = refused_push(
        f"refusing to allow {credential} to create or update workflow `{WORKFLOW}` without "
        "`workflow` scope"
    )
    assert said is not None
    assert "workflow scope" in said
    assert "GitHub App" not in said
    assert "--as owner" not in said


def test_a_long_workflow_name_with_a_token_in_it_is_cut_and_cleaned() -> None:
    path = f".github/workflows/{SECRET}/" + "a" * 200 + ".yml"
    said = refused_push(
        f"refusing to allow a GitHub App to create or update workflow `{path}` without "
        "`workflows` permission"
    )
    assert said is not None
    shown = sentence(RefusedError(said))
    assert SECRET not in shown
    assert len(shown) <= MAX_SENTENCE
    assert "workflows permission" in shown


@pytest.mark.parametrize(
    "printing",
    [
        "fatal: unable to access 'https://github.com/o/r.git/': The requested URL returned error: 503",
        "fatal: Authentication failed for 'https://github.com/o/r.git/'",
        "error: something went wrong on our side, try again",
        "remote: Internal Server Error",
        "error: GH013 without the words that follow it",
        "the branch is protected in my opinion",
        "this exceeds nothing",
    ],
)
def test_a_push_that_is_not_recognised_stays_retryable(tmp_path: Path, printing: str) -> None:
    repo = _repo(tmp_path)
    bare = _remote(tmp_path, printing)
    with pytest.raises(PublishError) as raised:
        _push(repo.root, str(bare), repo.git("rev-parse", "HEAD"), "relay/run-x", None)
    assert not isinstance(raised.value, RefusedError)


def test_the_protected_branch_sentence_names_the_prefix_the_branches_start_with() -> None:
    said = refused_push(GITHUB_TEXTS["a protected branch"])
    assert said is not None
    assert sentence(RefusedError(said)).endswith("branches that start with relay/run-.")
