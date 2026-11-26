import subprocess
from pathlib import Path

import pytest

from relay_cli.source import CHECKPOINT_REFS, _misattributed, capture, write_bundle
from repo_fixture import OWNERS, Repo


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

    result = capture(repo.root, include=("src", "README.md", "bin/data.bin"), owner_emails=OWNERS)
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
    result = capture(
        repo.root, include=("src/lib.rs",), exclude=("README.md",), owner_emails=OWNERS
    )
    assert result.problems == []
    assert result.excluded == ("README.md",)
    assert _blob(repo.root, f"{result.commit}:README.md") == b"# demo\n"


def test_the_same_work_checkpoints_to_the_same_commit(repo: Repo) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")
    first = capture(repo.root, include=("src/lib.rs",), owner_emails=OWNERS)
    second = capture(repo.root, include=("src/lib.rs",), owner_emails=OWNERS)
    assert first.commit == second.commit
    repo.write("src/lib.rs", "pub fn reach() { unreachable!() }\n")
    assert capture(repo.root, include=("src/lib.rs",), owner_emails=OWNERS).commit != first.commit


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
    result = capture(repo.root, include=("src/lib.rs",), owner_emails=OWNERS)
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


def test_the_bundle_outlives_the_branch_and_the_checkpoint_ref(repo: Repo, tmp_path: Path) -> None:
    repo.git("switch", "--quiet", "--create", "feature")
    repo.write("src/lib.rs", "pub fn reach() { 1 }\n")
    tip = repo.commit("unpushed work")
    result = capture(repo.root)
    bundle = tmp_path / "source.bundle"
    write_bundle(repo.root, result.commit, bundle)
    repo.git("switch", "--quiet", "main")
    repo.git("branch", "--quiet", "-D", "feature")
    repo.git("update-ref", "-d", f"{CHECKPOINT_REFS}/{tip}")

    restored = tmp_path / "restored"
    subprocess.run(["git", "init", "--quiet", "--bare", str(restored)], check=True)
    subprocess.run(
        ["git", "-C", str(restored), "fetch", "--quiet", str(bundle), "refs/relay/*:refs/relay/*"],
        check=True,
    )
    assert _blob(restored, f"{tip}:src/lib.rs") == b"pub fn reach() { 1 }\n"


def test_awkward_file_names_are_captured_literally(repo: Repo) -> None:
    repo.write("app/[slug]/page.tsx", "export default 1\n")
    repo.write("app/xslugx/page.tsx", "untouched neighbour\n")
    repo.write("docs/caf\u00e9 notes.md", "accents and a space\n")
    repo.write("a*.txt", "star\n")
    repo.write("ab.txt", "would match the star as a pattern\n")
    result = capture(
        repo.root,
        include=("app/[slug]/page.tsx", "docs/caf\u00e9 notes.md", "a*.txt"),
        owner_emails=OWNERS,
    )
    assert result.problems == []
    assert result.captured == ("a*.txt", "app/[slug]/page.tsx", "docs/caf\u00e9 notes.md")
    assert result.excluded == ("ab.txt", "app/xslugx/page.tsx")
    tree = repo.git("-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", result.commit)
    assert "ab.txt" not in tree.splitlines()
    assert "app/xslugx/page.tsx" not in tree.splitlines()


def test_renames_and_symlinks_are_captured(repo: Repo) -> None:
    repo.git("mv", "src/lib.rs", "src/reach.rs")
    (repo.root / "latest").symlink_to("src/reach.rs")
    before = repo.snapshot()
    result = capture(repo.root, include=("src", "latest"), owner_emails=OWNERS)
    assert result.problems == []
    assert result.captured == ("latest", "src/lib.rs", "src/reach.rs")
    assert repo.snapshot() == before
    tree = repo.git("ls-tree", "-r", result.commit).splitlines()
    assert any(line.startswith("120000 ") and line.endswith("\tlatest") for line in tree)
    assert not any(line.endswith("\tsrc/lib.rs") for line in tree)
    assert _blob(repo.root, f"{result.commit}:latest") == b"src/reach.rs"


def test_a_file_added_and_deleted_again_is_not_a_change(repo: Repo) -> None:
    repo.write("src/temp.rs", "fn gone() {}\n")
    repo.git("add", "src/temp.rs")
    (repo.root / "src/temp.rs").unlink()
    result = capture(repo.root)
    assert (result.problems, result.checkpoint) == ([], False)


def test_no_checkpoint_ref_is_left_when_the_capture_has_problems(repo: Repo) -> None:
    oid = "5" * 64
    repo.write(".gitattributes", "*.bin filter=lfs -text\n")
    repo.write(
        "model.bin", f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize 1\n"
    )
    repo.commit("add lfs pointer")
    repo.write("src/lib.rs", "pub fn reach() { 2 }\n")
    result = capture(repo.root, include=("src/lib.rs",), owner_emails=OWNERS)
    assert result.problems == [
        "model.bin is a Git LFS pointer whose object is not downloaded; run git lfs fetch"
    ]
    assert not result.checkpoint
    assert repo.git("for-each-ref", CHECKPOINT_REFS) == ""


def test_tracked_changes_inside_the_handoff_directory_are_not_dropped(repo: Repo) -> None:
    repo.write("docs/handoff/run.yaml", "tracked\n")
    repo.commit("track a handoff directory")
    repo.write("docs/handoff/run.yaml", "edited\n")
    repo.write("docs/handoff/preflight.md", "generated\n")
    result = capture(repo.root, ignore=repo.root / "docs/handoff")
    assert result.problems == [
        "docs/handoff/run.yaml has uncommitted changes; pass --include docs/handoff/run.yaml "
        "to capture them or --exclude docs/handoff/run.yaml to leave them out"
    ]


def test_credential_names_match_in_any_case(repo: Repo) -> None:
    repo.write(".ENV", "TOKEN=abc\n")
    repo.write("keys/ID_ED25519", "key\n")
    repo.write("deploy/prod.tfvars", "secret = 1\n")
    result = capture(repo.root, include=(".ENV", "keys", "deploy"))
    assert len(result.problems) == 3
    assert all("credential file" in problem for problem in result.problems)


def test_a_submodule_commit_that_was_never_pushed_is_a_problem(repo: Repo, tmp_path: Path) -> None:
    library = Repo(tmp_path / "library")
    library.root.mkdir()
    library.git("init", "--quiet")
    library.write("lib.txt", "v1\n")
    library.commit("v1")
    repo.git("submodule", "--quiet", "add", str(library.root), "vendor/library")
    repo.commit("add submodule")
    inner = Repo(repo.root / "vendor/library")
    inner.write("lib.txt", "v2, local only\n")
    local = inner.commit("v2")
    repo.commit("bump submodule to an unpushed commit")
    assert capture(repo.root).problems == [
        f"submodule vendor/library pins {local[:12]}, which is on no remote branch; "
        "push it from vendor/library so a worker can fetch it"
    ]


def _dirty(repo: Repo) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")


def _checkpoints(repo: Repo) -> str:
    return repo.git("for-each-ref", CHECKPOINT_REFS)


def test_uncommitted_work_with_no_owner_list_is_refused_before_any_object_exists(
    repo: Repo,
) -> None:
    _dirty(repo)
    objects = repo.git("count-objects", "-v")
    result = capture(repo.root, include=("src/lib.rs",))
    assert result.problems == [
        "the tree has uncommitted work, and a checkpoint of it would carry "
        "fixture@example.invalid; no --owner-email is set, so commit the work yourself, "
        "or pass --owner-email to allow the address"
    ]
    assert not result.checkpoint
    assert _checkpoints(repo) == ""
    assert repo.git("count-objects", "-v") == objects


def test_uncommitted_work_is_captured_when_the_address_is_listed_in_any_case(repo: Repo) -> None:
    _dirty(repo)
    result = capture(
        repo.root, include=("src/lib.rs",), owner_emails=("Other@x.test", "FIXTURE@Example.Invalid")
    )
    assert result.problems == []
    assert result.checkpoint
    assert repo.git("show", "-s", "--format=%ae %ce", result.commit) == (
        "fixture@example.invalid fixture@example.invalid"
    )


def test_an_address_that_is_not_listed_is_refused_and_named(repo: Repo) -> None:
    _dirty(repo)
    result = capture(repo.root, include=("src/lib.rs",), owner_emails=("someone@else.test",))
    assert len(result.problems) == 1
    assert (
        "would carry fixture@example.invalid, which is not an --owner-email address"
        in (result.problems[0])
    )
    assert _checkpoints(repo) == ""


def test_a_committer_that_differs_from_the_author_is_refused(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dirty(repo)
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "committer@elsewhere.test")
    result = capture(repo.root, include=("src/lib.rs",), owner_emails=OWNERS)
    assert len(result.problems) == 1
    assert "committer@elsewhere.test" in result.problems[0]
    assert _checkpoints(repo) == ""


def test_a_clean_checkout_needs_no_owner_list(repo: Repo) -> None:
    result = capture(repo.root)
    assert (result.problems, result.checkpoint) == ([], False)


def test_a_checkpoint_whose_addresses_differ_from_those_checked_is_reported(repo: Repo) -> None:
    _dirty(repo)
    made = capture(repo.root, include=("src/lib.rs",), owner_emails=OWNERS).commit
    problems = _misattributed(repo.root, made, ("a@x.test", "b@x.test"))
    assert problems == [
        "the checkpoint carries fixture@example.invalid and fixture@example.invalid, "
        "not the a@x.test and b@x.test that were checked"
    ]
    assert _misattributed(repo.root, made, ("FIXTURE@example.invalid",) * 2) == []
