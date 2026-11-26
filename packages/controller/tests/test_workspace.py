import os
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from relay_cli.source import write_bundle
from relay_controller.workspace import Change, Workspace, WorkspaceError
from relay_store.gitio import GitError
from repo_fixture import Repo

WHEN = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
IDENTITY = "relay <relay@localhost.invalid>"


@dataclass
class Source:
    bundle: Path
    head: str
    first: str


@pytest.fixture
def source(tmp_path: Path) -> Source:
    root = tmp_path / "source"
    root.mkdir()
    repo = Repo(root)
    repo.git("init", "--quiet")
    repo.write("a.txt", "alpha\n")
    repo.write("b.txt", "bravo\n")
    repo.write(".gitignore", "*.log\n")
    first = repo.commit("first")
    repo.write("a.txt", "alpha two\n")
    head = repo.commit("second")
    repo.git("update-ref", f"refs/relay/checkpoints/{head}", head)
    bundle = tmp_path / "source.bundle"
    write_bundle(root, head, bundle)
    return Source(bundle, head, first)


@pytest.fixture
def workspace(tmp_path: Path, source: Source) -> Workspace:
    made = Workspace(tmp_path / "ws", WHEN)
    made.import_bundle(source.bundle, source.head)
    return made


def git(tree: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(tree), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def edit(tree: Path, files: dict[str, str | None]) -> None:
    for name, content in files.items():
        if content is None:
            (tree / name).unlink()
        else:
            (tree / name).write_text(content)


def commit_with(workspace: Workspace, base: str, name: str, files: dict[str, str | None]) -> str:
    tree = workspace.checkout(base, name)
    edit(tree, files)
    made = workspace.commit_all(tree, name)
    workspace.remove(tree)
    return made


def test_import_then_checkout_gives_source_files(workspace: Workspace, source: Source) -> None:
    tree = workspace.checkout(source.head, "attempt-1")
    assert tree == workspace.repo.parent / "trees" / "attempt-1"
    assert (tree / "a.txt").read_text() == "alpha two\n"
    assert (tree / "b.txt").read_text() == "bravo\n"
    assert git(tree, "rev-parse", "HEAD") == source.head
    assert subprocess.run(["git", "-C", str(tree), "symbolic-ref", "-q", "HEAD"]).returncode == 1


def test_has_commit(workspace: Workspace, source: Source) -> None:
    assert workspace.has_commit(source.head)
    assert workspace.has_commit(source.first)
    assert not workspace.has_commit("0" * 40)
    assert not workspace.has_commit("--all")


def test_missing_commit_raises(tmp_path: Path, source: Source) -> None:
    with pytest.raises(WorkspaceError, match="does not contain"):
        Workspace(tmp_path / "ws", WHEN).import_bundle(source.bundle, "1" * 40)


def test_garbage_bundle_raises(tmp_path: Path, source: Source) -> None:
    junk = tmp_path / "junk.bundle"
    junk.write_text("not a bundle\n")
    with pytest.raises(WorkspaceError) as caught:
        Workspace(tmp_path / "ws", WHEN).import_bundle(junk, source.head)
    assert "\n" not in str(caught.value)


def test_second_import_is_harmless(workspace: Workspace, source: Source) -> None:
    workspace.import_bundle(source.bundle, source.head)
    assert workspace.has_commit(source.head)


def test_commit_all_picks_up_add_edit_delete(workspace: Workspace, source: Source) -> None:
    tree = workspace.checkout(source.head, "t")
    edit(tree, {"new.txt": "new\n", "a.txt": "changed\n", "b.txt": None, "debug.log": "x\n"})
    made = workspace.commit_all(tree, "work")
    assert git(tree, "rev-parse", "HEAD") == made
    assert git(tree, "rev-parse", "HEAD^") == source.head
    assert workspace.changed_paths(source.head, made) == ("a.txt", "b.txt", "new.txt")


def test_commit_all_allows_empty(workspace: Workspace, source: Source) -> None:
    tree = workspace.checkout(source.head, "t")
    made = workspace.commit_all(tree, "nothing")
    assert made != source.head
    assert workspace.changed_paths(source.head, made) == ()


def test_changed_paths_reports_rename_as_delete_and_add(
    workspace: Workspace, source: Source
) -> None:
    tree = workspace.checkout(source.head, "t")
    (tree / "b.txt").rename(tree / "c.txt")
    made = workspace.commit_all(tree, "rename")
    assert workspace.changed_paths(source.head, made) == ("b.txt", "c.txt")


def test_commits_are_deterministic_across_roots(tmp_path: Path, source: Source) -> None:
    ids = []
    for index in range(2):
        made = Workspace(tmp_path / f"ws{index}", WHEN)
        made.import_bundle(source.bundle, source.head)
        ids.append(commit_with(made, source.head, "t", {"a.txt": "x\n", "n.txt": "n\n"}))
    assert ids[0] == ids[1]


def test_commits_carry_relay_identity_and_when(workspace: Workspace, source: Source) -> None:
    made = commit_with(workspace, source.head, "t", {"n.txt": "n\n"})
    shown = git(
        workspace.repo,
        "log",
        "-1",
        "--format=%an <%ae>|%cn <%ce>|%ad|%cd",
        "--date=format:%Y-%m-%dT%H:%M:%S%z",
        made,
    )
    assert shown == f"{IDENTITY}|{IDENTITY}|2026-01-02T03:04:05+0000|2026-01-02T03:04:05+0000"


def test_merge_of_disjoint_edits(workspace: Workspace, source: Source) -> None:
    left = commit_with(workspace, source.head, "l", {"left.txt": "l\n"})
    right = commit_with(workspace, source.head, "r", {"right.txt": "r\n"})
    merged = workspace.merge(left, right, "merge")
    assert merged is not None
    assert git(workspace.repo, "rev-list", "--parents", "-1", merged).split()[1:] == [left, right]
    files = git(workspace.repo, "ls-tree", "-r", "--name-only", merged).split()
    assert {"left.txt", "right.txt"} <= set(files)
    assert git(workspace.repo, "log", "-1", "--format=%an <%ae>", merged) == IDENTITY


def test_merge_conflict_returns_none_and_leaves_refs(workspace: Workspace, source: Source) -> None:
    left = commit_with(workspace, source.head, "l", {"a.txt": "left\n"})
    right = commit_with(workspace, source.head, "r", {"a.txt": "right\n"})
    assert workspace.set_ref("refs/heads/main", left, None)
    before = git(workspace.repo, "for-each-ref")
    assert workspace.merge(left, right, "merge") is None
    assert git(workspace.repo, "for-each-ref") == before


def test_merge_fast_forwards(workspace: Workspace, source: Source) -> None:
    tip = commit_with(workspace, source.head, "t", {"n.txt": "n\n"})
    assert workspace.merge(source.head, tip, "m") == tip
    assert workspace.merge(tip, source.head, "m") == tip
    assert workspace.merge(tip, tip, "m") == tip


def test_merge_with_unknown_commit_raises(workspace: Workspace, source: Source) -> None:
    with pytest.raises(GitError):
        workspace.merge(source.head, "2" * 40, "m")


def test_is_ancestor(workspace: Workspace, source: Source) -> None:
    assert workspace.is_ancestor(source.first, source.head)
    assert not workspace.is_ancestor(source.head, source.first)


def test_set_ref_create_move_and_stale(workspace: Workspace, source: Source) -> None:
    name = "refs/heads/relay/run/abc"
    assert workspace.ref(name) is None
    assert workspace.set_ref(name, source.first, None)
    assert workspace.ref(name) == source.first
    assert not workspace.set_ref(name, source.head, None)
    assert not workspace.set_ref(name, source.head, source.head)
    assert workspace.ref(name) == source.first
    assert workspace.set_ref(name, source.head, source.first)
    assert workspace.ref(name) == source.head


def test_checkout_replaces_leftover_tree(workspace: Workspace, source: Source) -> None:
    first = workspace.checkout(source.head, "t")
    (first / "stale.txt").write_text("left behind\n")
    second = workspace.checkout(source.first, "t")
    assert second == first
    assert not (second / "stale.txt").exists()
    assert (second / "a.txt").read_text() == "alpha\n"


@pytest.mark.parametrize("name", ["", "a/b", "a\\b", ".hidden", ".."])
def test_checkout_rejects_bad_names(workspace: Workspace, source: Source, name: str) -> None:
    with pytest.raises(WorkspaceError):
        workspace.checkout(source.head, name)


def test_remove_deletes_ignored_files_and_is_repeatable(
    workspace: Workspace, source: Source
) -> None:
    tree = workspace.checkout(source.head, "t")
    (tree / "debug.log").write_text("ignored\n")
    (tree / "loose.txt").write_text("untracked\n")
    workspace.remove(tree)
    assert not tree.exists()
    assert git(workspace.repo, "worktree", "list").count("\n") == 0
    workspace.remove(tree)


def test_machine_config_is_ignored(workspace: Workspace, source: Source, tmp_path: Path) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    marker = tmp_path / "hook-ran"
    hook = hooks / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    hook.chmod(0o755)
    config = Path(os.environ["GIT_CONFIG_GLOBAL"])
    config.write_text(
        f"[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /nonexistent\n"
        f"[core]\n\thooksPath = {hooks}\n[user]\n\tname = Someone\n\temail = someone@example.invalid\n"
    )
    tree = workspace.checkout(source.head, "t")
    made = workspace.commit_all(tree, "work")
    assert not marker.exists()
    assert git(workspace.repo, "log", "-1", "--format=%an <%ae>|%G?", made) == f"{IDENTITY}|N"


def test_export_is_plain_files_with_no_repository(workspace: Workspace, source: Source) -> None:
    tree = workspace.export(source.head, "export-1")
    assert (tree / "a.txt").read_text() == "alpha two\n"
    assert (tree / "b.txt").read_text() == "bravo\n"
    assert not (tree / ".git").exists()
    ceiling = {"GIT_CEILING_DIRECTORIES": str(tree.parent)}
    found = subprocess.run(
        ["git", "-C", str(tree), "rev-parse", "--git-dir"],
        capture_output=True,
        env=os.environ | ceiling,
    )
    assert found.returncode != 0
    workspace.remove(tree)
    assert not tree.exists()


def test_changes_carry_the_raw_mode_of_what_was_added_or_deleted(
    workspace: Workspace, source: Source
) -> None:
    tree = workspace.checkout(source.head, "t")
    (tree / "link").symlink_to("a.txt")
    (tree / "run.sh").write_text("echo\n")
    (tree / "run.sh").chmod(0o755)
    (tree / "b.txt").unlink()
    made = workspace.commit_all(tree, "mixed")
    assert workspace.changes(source.head, made) == (
        Change("b.txt", "000000", True),
        Change("link", "120000", False),
        Change("run.sh", "100755", False),
    )


@pytest.mark.parametrize(
    ("attributes", "name", "content"),
    [
        ("needed.txt export-ignore\n", "needed.txt", "keep me\n"),
        ("stamp.txt export-subst\n", "stamp.txt", "$Format:%H$\n"),
        ("* text eol=crlf\n", "lines.txt", "a\nb\n"),
        ("* ident\n", "id.txt", "$Id$\n"),
    ],
)
def test_export_is_the_commits_bytes_whatever_its_attributes_say(
    workspace: Workspace, source: Source, attributes: str, name: str, content: str
) -> None:
    tree = workspace.checkout(source.head, "t")
    (tree / ".gitattributes").write_text(attributes)
    (tree / name).write_text(content)
    made = workspace.commit_all(tree, "attributes")
    workspace.remove(tree)

    exported = workspace.export(made, "attrs")
    stored = subprocess.run(
        ["git", "-C", str(workspace.repo), "cat-file", "blob", f"{made}:{name}"],
        capture_output=True,
        check=True,
    ).stdout
    assert (exported / name).read_bytes() == stored == content.encode()
    assert (exported / ".gitattributes").read_text() == attributes


def test_export_keeps_the_executable_bit_and_lives_outside_the_workspace(
    workspace: Workspace, source: Source
) -> None:
    tree = workspace.checkout(source.head, "t")
    (tree / "run.sh").write_text("echo\n")
    (tree / "run.sh").chmod(0o755)
    made = workspace.commit_all(tree, "script")
    exported = workspace.export(made, "mode")
    assert os.access(exported / "run.sh", os.X_OK)
    assert not os.access(exported / "a.txt", os.X_OK)
    assert workspace.root not in exported.parents
    workspace.remove(exported)
    assert not exported.exists()
