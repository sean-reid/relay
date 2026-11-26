import subprocess
from pathlib import Path

from relay_cli.source import CHECKPOINT_REFS, capture, write_bundle
from repo_fixture import Repo


def _blob(root: Path, spec: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), "cat-file", "blob", spec], capture_output=True, check=True
    ).stdout


def test_a_clean_checkout_is_captured_at_head(repo: Repo) -> None:
    head = repo.git("rev-parse", "HEAD")
    result = capture(repo.root)
    assert result.problems == []
    assert (result.commit, result.checkpoint, result.captured) == (head, False, ())


def test_unselected_tracked_changes_reject_the_capture(repo: Repo) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")
    before = repo.snapshot()
    result = capture(repo.root)
    assert result.problems == [
        "src/lib.rs has uncommitted changes; pass --include src/lib.rs to capture them "
        "or --exclude src/lib.rs to leave them out"
    ]
    assert repo.snapshot() == before
    assert repo.git("for-each-ref", CHECKPOINT_REFS) == ""


def test_selected_dirty_work_is_captured_exactly_and_nothing_else_moves(repo: Repo) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")
    repo.write("src/new.rs", "pub fn added() {}\n")
    repo.write("notes/private.txt", "unrelated\n")
    repo.write("bin/data.bin", bytes(range(256)))
    (repo.root / "README.md").unlink()
    repo.git("add", "src/new.rs")
    before = repo.snapshot()

    result = capture(repo.root, include=("src", "README.md", "bin/data.bin"))
    assert result.problems == []
    assert result.checkpoint
    assert result.captured == ("README.md", "bin/data.bin", "src/lib.rs", "src/new.rs")
    assert result.excluded == ("notes/private.txt",)
    assert repo.snapshot() == before

    assert _blob(repo.root, f"{result.commit}:src/lib.rs") == b"pub fn reach() { todo!() }\n"
    assert _blob(repo.root, f"{result.commit}:src/new.rs") == b"pub fn added() {}\n"
    assert _blob(repo.root, f"{result.commit}:bin/data.bin") == bytes(range(256))
    tree = repo.git("ls-tree", "-r", "--name-only", result.commit).splitlines()
    assert "README.md" not in tree
    assert "notes/private.txt" not in tree
    assert repo.git("rev-parse", f"{result.commit}^") == result.base_commit
    assert repo.git("rev-parse", f"{CHECKPOINT_REFS}/{result.commit}") == result.commit


def test_an_explicit_exclusion_leaves_a_tracked_change_out(repo: Repo) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")
    repo.write("README.md", "# demo\n\nlocal note\n")
    result = capture(repo.root, include=("src/lib.rs",), exclude=("README.md",))
    assert result.problems == []
    assert result.excluded == ("README.md",)
    assert _blob(repo.root, f"{result.commit}:README.md") == b"# demo\n"


def test_the_same_work_checkpoints_to_the_same_commit(repo: Repo) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")
    first = capture(repo.root, include=("src/lib.rs",))
    second = capture(repo.root, include=("src/lib.rs",))
    assert first.commit == second.commit
    repo.write("src/lib.rs", "pub fn reach() { unreachable!() }\n")
    assert capture(repo.root, include=("src/lib.rs",)).commit != first.commit


def test_selectors_must_name_something_and_not_contradict(repo: Repo) -> None:
    repo.write("src/lib.rs", "changed\n")
    result = capture(repo.root, include=("src/lib.rs", "missing.rs"), exclude=("src",))
    assert "missing.rs names no changed or untracked file" in result.problems
    assert "src/lib.rs is both included and excluded" in result.problems


def test_credential_files_are_never_captured(repo: Repo) -> None:
    repo.write(".env", "TOKEN=abc\n")
    repo.write("deploy/id_rsa", "key\n")
    result = capture(repo.root, include=(".env", "deploy"))
    assert result.problems == [
        ".env looks like a credential file and is never captured; exclude it",
        "deploy/id_rsa looks like a credential file and is never captured; exclude it",
    ]
    assert not result.checkpoint


def test_ignored_files_are_not_offered(repo: Repo) -> None:
    repo.write("target/debug/out", "build output\n")
    result = capture(repo.root)
    assert (result.problems, result.excluded) == ([], ())


def test_a_missing_lfs_object_is_a_named_problem(repo: Repo) -> None:
    oid = "4d7a214614ab2935c943f9e0ff69d22eadbb8f32b1258daaa5e2ca24d17e2393"
    repo.write(".gitattributes", "*.bin filter=lfs diff=lfs merge=lfs -text\n")
    repo.write(
        "model.bin", f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize 12\n"
    )
    repo.write("plain.bin", "not a pointer\n")
    repo.commit("add lfs pointer")
    result = capture(repo.root)
    assert result.lfs_paths == ("model.bin",)
    assert result.problems == [
        "model.bin is a Git LFS pointer whose object is not downloaded; run git lfs fetch"
    ]
    stored = repo.root / ".git" / "lfs" / "objects" / oid[:2] / oid[2:4]
    stored.mkdir(parents=True)
    (stored / oid).write_bytes(b"twelve bytes")
    assert capture(repo.root).problems == []


def test_submodules_are_recorded_and_must_match_the_pinned_commit(
    repo: Repo, tmp_path: Path
) -> None:
    library = Repo(tmp_path / "library")
    library.root.mkdir()
    library.git("init", "--quiet")
    library.write("lib.txt", "v1\n")
    pinned = library.commit("v1")
    repo.git("submodule", "--quiet", "add", str(library.root), "vendor/library")
    repo.commit("add submodule")

    result = capture(repo.root)
    assert result.problems == []
    (module,) = result.submodules
    assert (module.path, module.commit, module.url) == ("vendor/library", pinned, str(library.root))

    (repo.root / "vendor/library/lib.txt").write_text("edited\n")
    problems = capture(repo.root, exclude=("vendor/library",)).problems
    assert problems == [
        "submodule vendor/library has uncommitted changes that would not be captured"
    ]


def test_the_bundle_recovers_the_checkpoint_without_the_original_repository(
    repo: Repo, tmp_path: Path
) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")
    result = capture(repo.root, include=("src/lib.rs",))
    bundle = tmp_path / "source.bundle"
    digest = write_bundle(repo.root, result.commit, bundle)
    assert len(digest) == 64
    assert write_bundle(repo.root, result.commit, tmp_path / "again.bundle") == digest

    restored = tmp_path / "restored"
    subprocess.run(["git", "init", "--quiet", "--bare", str(restored)], check=True)
    subprocess.run(
        ["git", "-C", str(restored), "fetch", "--quiet", str(bundle), "refs/relay/*:refs/relay/*"],
        check=True,
    )
    assert _blob(restored, f"{result.commit}:src/lib.rs") == b"pub fn reach() { todo!() }\n"
    assert repo.git("rev-parse", "main") == result.base_commit
