import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from relay_cli.prepare import prepare
from relay_domain.bundle import BundleIndex
from repo_fixture import OWNERS, Repo

HELD = "heldout/rust"
FILE = f"{HELD}/tests/hidden.rs"


def alter(handoff: Path, change: Callable[[list[dict[str, Any]]], None]) -> None:
    path = handoff / "acceptance.json"
    data = json.loads(path.read_text())
    change(data["checks"])
    path.write_text(json.dumps(data))


def hold(handoff: Path, directory: str = HELD, **more: object) -> None:
    def change(checks: list[dict[str, Any]]) -> None:
        checks[0].update(held_out=directory, **more)

    alter(handoff, change)


def hide(handoff: Path, name: str = FILE, content: str = "assert!(reach());\n") -> None:
    target = handoff / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)


def commit_only(repo: Repo, path: str, content: str) -> None:
    repo.write(path, content)
    repo.git("add", "-f", "--", path)
    repo.git("commit", "--quiet", "--message", f"add {path}")


def problems(repo: Repo, handoff: Path, **options: Any) -> list[str]:
    result = prepare(handoff, repo.root, **options)
    assert not result.ready
    assert not (handoff / "bundle.json").exists()
    return result.problems


def test_an_accepted_handoff_lists_the_held_out_files_in_the_bundle_index(
    repo: Repo, handoff: Path
) -> None:
    hold(handoff, feedback_pattern=r"test \w+ failed")
    hide(handoff)
    hide(handoff, f"{HELD}/tests/data/cases.txt", "1 2 3\n")
    result = prepare(handoff, repo.root)
    assert result.problems == []
    index = BundleIndex.model_validate_json((handoff / "bundle.json").read_text())
    held = {entry.path: entry for entry in index.files if entry.path.startswith("heldout/")}
    assert sorted(held) == [f"{HELD}/tests/data/cases.txt", FILE]
    assert held[FILE].size == len("assert!(reach());\n")
    first = index.content_sha256

    hide(handoff, content="assert!(!reach());\n")
    changed = prepare(handoff, repo.root).index
    assert changed is not None
    assert changed.content_sha256 != first


def test_a_missing_held_out_directory_is_refused(repo: Repo, handoff: Path) -> None:
    hold(handoff)
    assert problems(repo, handoff) == [f"check rust-tests holds out {HELD}, which has no files"]


def test_an_empty_held_out_directory_is_refused(repo: Repo, handoff: Path) -> None:
    hold(handoff)
    (handoff / HELD).mkdir(parents=True)
    assert problems(repo, handoff) == [f"check rust-tests holds out {HELD}, which has no files"]


def test_a_symlink_among_the_held_out_files_is_refused(
    repo: Repo, handoff: Path, tmp_path: Path
) -> None:
    hold(handoff)
    hide(handoff)
    elsewhere = tmp_path / "elsewhere.rs"
    elsewhere.write_text("outside\n")
    (handoff / HELD / "tests" / "linked.rs").symlink_to(elsewhere)
    assert problems(repo, handoff) == [
        f"{HELD}/tests/linked.rs is a symlink; bundles hold plain files"
    ]


def test_a_symlinked_held_out_directory_is_refused(
    repo: Repo, handoff: Path, tmp_path: Path
) -> None:
    hold(handoff)
    real = tmp_path / "real"
    (real / "tests").mkdir(parents=True)
    (real / "tests" / "hidden.rs").write_text("x\n")
    (handoff / "heldout").mkdir()
    (handoff / HELD).symlink_to(real)
    found = problems(repo, handoff)
    assert f"{HELD} is a symlink; bundles hold plain files" in found


def test_a_fifo_among_the_held_out_files_is_refused(repo: Repo, handoff: Path) -> None:
    hold(handoff)
    hide(handoff)
    os.mkfifo(handoff / HELD / "tests" / "pipe")
    assert problems(repo, handoff) == [
        f"{HELD}/tests/pipe is not a regular file; bundles hold plain files"
    ]


def test_a_landing_path_that_exists_in_the_source_is_refused(repo: Repo, handoff: Path) -> None:
    commit_only(repo, "tests/hidden.rs", "// visible\n")
    hold(handoff)
    hide(handoff)
    assert problems(repo, handoff) == [
        "check rust-tests lands a file at tests/hidden.rs, which is in the source commit"
    ]


def test_a_landing_path_under_a_file_in_the_source_is_refused(repo: Repo, handoff: Path) -> None:
    commit_only(repo, "tests", "a file where a directory is wanted\n")
    hold(handoff)
    hide(handoff)
    assert problems(repo, handoff) == [
        "check rust-tests lands tests/hidden.rs under tests, a file in the source commit"
    ]


def test_a_landing_path_a_task_may_write_is_refused(repo: Repo, handoff: Path) -> None:
    hold(handoff)
    hide(handoff, f"{HELD}/src/hidden.rs")
    assert problems(repo, handoff) == [
        "task rust-implementation may write src/**, which covers src/hidden.rs, "
        "held out by check rust-tests"
    ]


def test_a_held_out_file_tracked_in_the_source_commit_is_refused(repo: Repo, handoff: Path) -> None:
    hold(handoff)
    hide(handoff)
    path = (handoff / FILE).relative_to(repo.root).as_posix()
    repo.git("add", "-f", "--", path)
    repo.git("commit", "--quiet", "--message", "track a held-out file")
    assert problems(repo, handoff) == [f"{FILE} is tracked in the source commit"]


def test_a_held_out_file_that_would_be_captured_is_refused(repo: Repo, handoff: Path) -> None:
    hold(handoff)
    hide(handoff)
    path = (handoff / FILE).relative_to(repo.root).as_posix()
    repo.git("add", "-f", "--", path)
    repo.git("commit", "--quiet", "--message", "track a held-out file")
    (handoff / FILE).write_text("assert!(changed());\n")
    found = problems(repo, handoff, include=(path,), owner_emails=OWNERS)
    assert f"{FILE} is tracked in the source commit" in found
    assert f"{FILE} would be captured into the source bundle" in found


def test_a_pattern_that_does_not_compile_is_refused(repo: Repo, handoff: Path) -> None:
    hold(handoff, feedback_pattern="(unclosed")
    hide(handoff)
    found = problems(repo, handoff)
    assert len(found) == 1
    assert "feedback pattern that does not compile" in found[0]


def test_a_pattern_without_held_out_files_is_refused(repo: Repo, handoff: Path) -> None:
    alter(handoff, lambda checks: checks[0].update(feedback_pattern="x"))
    found = problems(repo, handoff)
    assert len(found) == 1
    assert "feedback pattern without held-out files" in found[0]


def test_held_out_files_on_a_check_that_is_not_a_command_are_refused(
    repo: Repo, handoff: Path
) -> None:
    alter(handoff, lambda checks: checks[1].update(held_out=HELD))
    hide(handoff)
    found = problems(repo, handoff)
    assert len(found) == 1
    assert "holds out files but is not a command check" in found[0]


def test_two_checks_landing_different_content_on_one_path_are_refused(
    repo: Repo, handoff: Path
) -> None:
    def change(checks: list[dict[str, Any]]) -> None:
        checks[0]["held_out"] = HELD
        checks.append({**checks[0], "id": "rust-tests-two", "held_out": "heldout/other"})

    alter(handoff, change)
    hide(handoff)
    hide(handoff, "heldout/other/tests/hidden.rs", "assert!(other());\n")
    assert problems(repo, handoff) == [
        "checks rust-tests and rust-tests-two land different content at tests/hidden.rs"
    ]


def test_two_checks_may_share_one_held_out_directory(repo: Repo, handoff: Path) -> None:
    def change(checks: list[dict[str, Any]]) -> None:
        checks[0]["held_out"] = HELD
        checks.append({**checks[0], "id": "rust-tests-two"})

    alter(handoff, change)
    hide(handoff)
    assert prepare(handoff, repo.root).problems == []


def test_a_held_out_directory_inside_another_is_refused(repo: Repo, handoff: Path) -> None:
    def change(checks: list[dict[str, Any]]) -> None:
        checks[0]["held_out"] = HELD
        checks.append({**checks[0], "id": "rust-tests-two", "held_out": f"{HELD}/tests"})

    alter(handoff, change)
    hide(handoff)
    assert problems(repo, handoff) == [
        "checks rust-tests and rust-tests-two hold out directories that contain one another"
    ]


def test_a_held_out_directory_that_holds_a_bundle_file_is_refused(
    repo: Repo, handoff: Path
) -> None:
    hold(handoff, "attachments")
    hide(handoff, "attachments/tests/hidden.rs")
    assert problems(repo, handoff) == [
        "check rust-tests holds out attachments/tests/hidden.rs, which the bundle needs"
    ]
