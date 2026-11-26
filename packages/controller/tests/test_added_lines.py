from pathlib import Path

import pytest
from tree_support import EXECUTABLE, FILE, GITLINK, SYMLINK, commit_tree, workspace_holding

from relay_controller.workspace import TooLargeError, Workspace
from relay_store.gitio import GitError
from repo_fixture import Repo

BIG = {"max_files": 100, "max_bytes": 10_000, "max_stream": 1_000_000}


@pytest.fixture
def made(repo: Repo, tmp_path: Path) -> Workspace:
    return workspace_holding(repo, tmp_path / "workspace")


def added(
    repo: Repo,
    workspace: Workspace,
    before: dict[str, tuple[str, bytes]],
    after: dict[str, tuple[str, bytes]],
    **limits: int,
) -> dict[str, bytes]:
    base = commit_tree(repo, before)
    candidate = commit_tree(repo, after, base)
    workspace._git(workspace.repo, "fetch", "--quiet", str(repo.root), "+refs/keep/*:refs/keep/*")
    return workspace.added_lines(base, candidate, **(BIG | limits))


def test_only_the_added_lines_of_each_changed_file_are_returned(
    repo: Repo, made: Workspace
) -> None:
    found = added(
        repo,
        made,
        {"a": (FILE, b"one\ntwo\n"), "same": (FILE, b"s\n"), "gone": (FILE, b"g\n")},
        {"a": (FILE, b"one\nthree\ntwo\nfour\n"), "same": (FILE, b"s\n"), "new": (FILE, b"n\n")},
    )
    assert found == {"a": b"three\nfour\n", "new": b"n\n"}


def test_a_mode_only_change_is_an_empty_entry(repo: Repo, made: Workspace) -> None:
    found = added(repo, made, {"run": (FILE, b"x\n")}, {"run": (EXECUTABLE, b"x\n")})
    assert found == {"run": b""}


def test_a_file_with_no_trailing_newline_gives_its_line(repo: Repo, made: Workspace) -> None:
    found = added(repo, made, {"a": (FILE, b"one\n")}, {"a": (FILE, b"one\ntwo")})
    assert found == {"a": b"two\n"}


@pytest.mark.parametrize(
    "name", ["with space.txt", "new\nline.txt", "tab\there", "café ‮.txt", "q\"uote'"]
)
def test_awkward_names_are_read_from_the_raw_records(
    repo: Repo, made: Workspace, name: str
) -> None:
    found = added(
        repo, made, {"keep": (FILE, b"k\n")}, {"keep": (FILE, b"k\n"), name: (FILE, b"x\n")}
    )
    assert found == {name: b"x\n"}


def test_a_name_that_is_not_utf8_comes_back_as_surrogate_escapes(
    repo: Repo, made: Workspace
) -> None:
    raw = b"bad-\xff-name"
    name = raw.decode(errors="surrogateescape")
    found = added(
        repo, made, {"keep": (FILE, b"k\n")}, {"keep": (FILE, b"k\n"), name: (FILE, b"x\n")}
    )
    assert list(found) == [name]
    assert next(iter(found)).encode(errors="surrogateescape") == raw


@pytest.mark.parametrize(
    "line", ["+++ b/other", "--- a/other", "diff --git a/x b/x", "@@ -1 +1 @@", "index 1..2", ""]
)
def test_an_added_line_that_looks_like_diff_syntax_stays_in_its_own_file(
    repo: Repo, made: Workspace, line: str
) -> None:
    after = {
        "first": (FILE, f"{line}\n".encode()),
        "second": (FILE, b"plain\n"),
        "third": (FILE, f"x\n{line}\ny\n".encode()),
    }
    found = added(repo, made, {"keep": (FILE, b"k\n")}, {"keep": (FILE, b"k\n")} | after)
    assert found == {
        "first": f"{line}\n".encode(),
        "second": b"plain\n",
        "third": f"x\n{line}\ny\n".encode(),
    }


def test_a_file_with_a_nul_byte_still_yields_its_lines(repo: Repo, made: Workspace) -> None:
    found = added(
        repo,
        made,
        {"keep": (FILE, b"k\n")},
        {"keep": (FILE, b"k\n"), "bin": (FILE, b"\0\0marker\n")},
    )
    assert found == {"bin": b"\0\0marker\n"}


def test_a_symlink_turned_into_a_file_pairs_with_the_patch_that_creates_it(
    repo: Repo, made: Workspace
) -> None:
    found = added(
        repo,
        made,
        {"link": (SYMLINK, b"target"), "after": (FILE, b"a\n")},
        {"link": (FILE, b"now text\n"), "after": (FILE, b"a\nb\n")},
    )
    assert found == {"link": b"now text\n", "after": b"b\n"}


def test_a_file_turned_into_a_symlink_or_a_submodule_is_left_out_without_shifting_the_rest(
    repo: Repo, made: Workspace
) -> None:
    found = added(
        repo,
        made,
        {"a": (FILE, b"x\n"), "b": (FILE, b"y\n"), "c": (FILE, b"c\n")},
        {"a": (SYMLINK, b"zz"), "b": (GITLINK, b""), "c": (FILE, b"c\nmore\n")},
    )
    assert found == {"c": b"more\n"}


def test_the_stream_cap_counts_removed_text_too(repo: Repo, made: Workspace) -> None:
    lines = b"".join(b"line %d\n" % n for n in range(500))
    with pytest.raises(TooLargeError):
        added(repo, made, {"a": (FILE, lines)}, {"a": (FILE, b"line 0\n")}, max_stream=1000)
    assert added(repo, made, {"a": (FILE, lines)}, {"a": (FILE, b"line 0\n")}) == {"a": b""}


def test_the_file_and_byte_caps_raise(repo: Repo, made: Workspace) -> None:
    two = {"a": (FILE, b"a\n"), "b": (FILE, b"b\n")}
    with pytest.raises(TooLargeError):
        added(repo, made, {}, two, max_files=1)
    with pytest.raises(TooLargeError):
        added(repo, made, {}, {"a": (FILE, b"x" * 50 + b"\n")}, max_bytes=20)


def test_a_git_failure_and_a_git_timeout_are_errors(made: Workspace) -> None:
    with pytest.raises(GitError, match="failed with status"):
        made._stream(("rev-parse", "--verify", "absent"), 1000, 10)
    with pytest.raises(GitError, match="timed out"):
        made._stream(("-c", "alias.slow=!sleep 20", "slow"), 1000, 0.5)
