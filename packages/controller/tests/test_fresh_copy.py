import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest
from check_support import sh

from relay_controller import held_out
from relay_controller.check_result import Executed
from relay_controller.checks import LOCAL, run_checks
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.tasks import CheckRecord

COMMIT = "d" * 40
HIDDEN = "checks/hidden.sh"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "exports" / "relay-demo-abcdefgh"
    path.mkdir(parents=True)
    (path / "present.txt").write_text("here\n")
    return path


def beside(tree: Path) -> list[Path]:
    return [path for path in tree.parent.iterdir() if path != tree]


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    found: list[str] = []
    real = tempfile.mkdtemp

    def record(*args: Any, **kwargs: Any) -> str:
        path: str = real(*args, **kwargs)
        if kwargs.get("dir") is not None:
            found.append(path)
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", record)
    return found


def named(check: CheckDefinition, name: str) -> CheckDefinition:
    return check.model_copy(update={"id": name})


def run(
    checks: list[CheckDefinition], tree: Path, tmp_path: Path, runner: Any = LOCAL, **options: Any
) -> dict[str, CheckOutcome]:
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    records = run_checks(checks, tree, COMMIT, run_dir, "evidence", runner, **options)
    return {record.check_id: record.outcome for record in records}


class Recording:
    isolated = False

    def __init__(self, behave: Any = None) -> None:
        self.trees: list[Path] = []
        self.behave = behave

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        self.trees.append(tree)
        log.touch()
        if self.behave is not None:
            return self.behave(tree)  # type: ignore[no-any-return]
        return Executed(CheckOutcome.PASSED, 0, "")


def test_each_check_runs_in_a_directory_of_its_own_and_never_in_the_export(
    tree: Path, tmp_path: Path
) -> None:
    runner = Recording()
    checks = [named(sh("true"), "a"), named(sh("true"), "b")]
    assert run(checks, tree, tmp_path, runner) == dict.fromkeys("ab", CheckOutcome.PASSED)
    first, second = runner.trees
    assert tree not in (first, second)
    assert first != second
    for copy in (first, second):
        assert copy.parent == tree.parent
        assert copy.name.startswith(tree.name[:-8])
        assert len(str(copy)) == len(str(tree))


def test_what_a_check_writes_is_seen_by_no_later_check_and_not_by_the_export(
    tree: Path, tmp_path: Path
) -> None:
    writer = named(sh("echo changed > present.txt; echo new > leaked.txt"), "writer")
    reader = named(sh('test "$(cat present.txt)" = here && test ! -e leaked.txt'), "reader")
    assert run([writer, reader], tree, tmp_path) == dict.fromkeys(
        ("writer", "reader"), CheckOutcome.PASSED
    )
    assert (tree / "present.txt").read_text() == "here\n"
    assert not (tree / "leaked.txt").exists()


def test_a_file_an_earlier_check_made_at_a_landing_does_not_stop_the_held_out_check(
    tree: Path, tmp_path: Path
) -> None:
    stored = tmp_path / "stored.sh"
    stored.write_text("test -s present.txt\n")
    writer = named(sh(f"mkdir -p checks && echo evil > {HIDDEN}"), "writer")
    held = named(sh(f"sh {HIDDEN}", held_out="heldout"), "held")
    outcomes = run([writer, held], tree, tmp_path, held_out={"held": {HIDDEN: stored}})
    assert outcomes == {"writer": CheckOutcome.PASSED, "held": CheckOutcome.PASSED}


def test_a_held_out_check_does_not_see_what_an_earlier_check_wrote_to_the_tree(
    tree: Path, tmp_path: Path
) -> None:
    stored = tmp_path / "stored.sh"
    stored.write_text("test ! -e leaked.txt\n")
    writer = named(sh("echo new > leaked.txt"), "writer")
    held = named(sh(f"sh {HIDDEN}", held_out="heldout"), "held")
    outcomes = run([writer, held], tree, tmp_path, held_out={"held": {HIDDEN: stored}})
    assert outcomes["held"] is CheckOutcome.PASSED


def test_nothing_is_left_after_a_pass_a_failure_and_a_timeout(
    tree: Path, tmp_path: Path, made: list[str]
) -> None:
    checks = [
        named(sh("echo a > a.txt"), "passes"),
        named(sh("echo b > b.txt; exit 1"), "fails"),
        named(sh("echo c > c.txt; sleep 30", timeout_seconds=1), "times-out"),
    ]
    outcomes = run(checks, tree, tmp_path)
    assert outcomes == {
        "passes": CheckOutcome.PASSED,
        "fails": CheckOutcome.FAILED,
        "times-out": CheckOutcome.FAILED,
    }
    assert len(made) == 3
    assert beside(tree) == []


def test_nothing_is_left_after_a_check_that_raises(
    tree: Path, tmp_path: Path, made: list[str]
) -> None:
    def explode(copy: Path) -> Executed:
        (copy / "marker").write_text("x")
        raise RuntimeError("the runner broke")

    with pytest.raises(RuntimeError):
        run([sh("true")], tree, tmp_path, Recording(explode))
    assert len(made) == 1
    assert beside(tree) == []


def test_nothing_is_left_when_a_check_locks_its_copy(
    tree: Path, tmp_path: Path, made: list[str]
) -> None:
    locker = sh("mkdir d && echo a > d/f && chmod 0400 d/f && chmod 0500 d")
    assert run([locker], tree, tmp_path) == {"unit": CheckOutcome.PASSED}
    assert len(made) == 1
    assert beside(tree) == []


def test_a_copy_that_cannot_be_made_is_an_environment_error_for_that_check_only(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tempfile.mkdtemp
    calls: list[int] = []

    def failing_once(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        if len(calls) == 1:
            raise OSError(28, "No space left on device")
        return str(real(*args, **kwargs))

    monkeypatch.setattr(tempfile, "mkdtemp", failing_once)
    outcomes = run([named(sh("true"), "a"), named(sh("true"), "b")], tree, tmp_path)
    assert outcomes == {"a": CheckOutcome.ENVIRONMENT_ERROR, "b": CheckOutcome.PASSED}
    assert beside(tree) == []


def only(check: CheckDefinition, tree: Path, tmp_path: Path, **options: Any) -> CheckRecord:
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    (record,) = run_checks([check], tree, COMMIT, run_dir, "evidence", LOCAL, **options)
    return record


def log_of(tmp_path: Path) -> str:
    return (tmp_path / "run" / "evidence" / "unit.log").read_text()


needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root reads unreadable files")


def test_a_path_that_just_fits_in_the_export_fits_in_the_copy(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tree.parent))
    limit = os.pathconf(tree, "PC_PATH_MAX") - 1
    folder = tree
    while limit - len(str(folder)) - 1 > 255:
        folder = folder / ("d" * 200)
        folder.mkdir()
    target = folder / ("f" * (limit - len(str(folder)) - 1))
    target.write_text("deep\n")
    assert len(str(target)) == limit
    record = only(sh("test -s present.txt"), tree, tmp_path)
    assert record.outcome is CheckOutcome.PASSED
    assert beside(tree) == []


@needs_permissions
def test_a_tree_that_cannot_be_read_is_an_environment_error_and_leaves_no_copy(
    tree: Path, tmp_path: Path
) -> None:
    (tree / "secret.txt").write_text("x")
    (tree / "secret.txt").chmod(0)
    record = only(sh("true"), tree, tmp_path)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == "check unit could not be run"
    assert "the tree could not be copied or removed" in log_of(tmp_path)
    assert beside(tree) == []


@needs_permissions
def test_what_a_copy_failure_writes_to_the_log_is_capped(tree: Path, tmp_path: Path) -> None:
    for number in range(100):
        unreadable = tree / f"{number:03d}-{'n' * 100}"
        unreadable.write_text("x")
        unreadable.chmod(0)
    record = only(sh("true"), tree, tmp_path)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    lines = log_of(tmp_path).splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("relay: the tree could not be copied or removed: ")
    assert len(lines[0]) <= len("relay: the tree could not be copied or removed: ") + 500


def test_a_copy_that_cannot_be_removed_after_a_pass_is_an_environment_error(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(held_out, "_discard", lambda scratch: False)
    record = only(sh("echo ran"), tree, tmp_path)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == "check unit could not be run"
    text = log_of(tmp_path)
    assert "ran\n" in text
    assert "the overlay copy could not be removed" in text
    for leftover in beside(tree):
        shutil.rmtree(leftover)
