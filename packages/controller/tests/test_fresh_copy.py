import os
import tempfile
from pathlib import Path
from typing import Any

import pytest
from check_support import sh

from relay_controller.check_result import Executed
from relay_controller.checks import LOCAL, run_checks
from relay_domain.acceptance import CheckDefinition, CheckOutcome

COMMIT = "d" * 40
HIDDEN = "checks/hidden.sh"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "tree"
    path.mkdir()
    (path / "present.txt").write_text("here\n")
    return path


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "scratch"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


@pytest.fixture
def made(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    found: list[str] = []
    real = tempfile.mkdtemp

    def record(*args: Any, **kwargs: Any) -> str:
        path: str = real(*args, **kwargs)
        if str(kwargs.get("prefix", "")).startswith("relay-check-"):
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
    tree: Path, tmp_path: Path, scratch: Path
) -> None:
    runner = Recording()
    checks = [named(sh("true"), "a"), named(sh("true"), "b")]
    assert run(checks, tree, tmp_path, runner) == dict.fromkeys("ab", CheckOutcome.PASSED)
    first, second = runner.trees
    assert tree not in (first, second)
    assert first != second
    assert (first.name, second.name) == (tree.name, tree.name)


def test_what_a_check_writes_is_seen_by_no_later_check_and_not_by_the_export(
    tree: Path, tmp_path: Path, scratch: Path
) -> None:
    writer = named(sh("echo changed > present.txt; echo new > leaked.txt"), "writer")
    reader = named(sh('test "$(cat present.txt)" = here && test ! -e leaked.txt'), "reader")
    assert run([writer, reader], tree, tmp_path) == dict.fromkeys(
        ("writer", "reader"), CheckOutcome.PASSED
    )
    assert (tree / "present.txt").read_text() == "here\n"
    assert not (tree / "leaked.txt").exists()


def test_a_file_an_earlier_check_made_at_a_landing_does_not_stop_the_held_out_check(
    tree: Path, tmp_path: Path, scratch: Path
) -> None:
    stored = tmp_path / "stored.sh"
    stored.write_text("test -s present.txt\n")
    writer = named(sh(f"mkdir -p checks && echo evil > {HIDDEN}"), "writer")
    held = named(sh(f"sh {HIDDEN}", held_out="heldout"), "held")
    outcomes = run([writer, held], tree, tmp_path, held_out={"held": {HIDDEN: stored}})
    assert outcomes == {"writer": CheckOutcome.PASSED, "held": CheckOutcome.PASSED}


def test_a_held_out_check_does_not_see_what_an_earlier_check_wrote_to_the_tree(
    tree: Path, tmp_path: Path, scratch: Path
) -> None:
    stored = tmp_path / "stored.sh"
    stored.write_text("test ! -e leaked.txt\n")
    writer = named(sh("echo new > leaked.txt"), "writer")
    held = named(sh(f"sh {HIDDEN}", held_out="heldout"), "held")
    outcomes = run([writer, held], tree, tmp_path, held_out={"held": {HIDDEN: stored}})
    assert outcomes["held"] is CheckOutcome.PASSED


def test_nothing_is_left_after_a_pass_a_failure_and_a_timeout(
    tree: Path, tmp_path: Path, scratch: Path, made: list[str]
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
    assert list(scratch.iterdir()) == []


def test_nothing_is_left_after_a_check_that_raises(
    tree: Path, tmp_path: Path, scratch: Path, made: list[str]
) -> None:
    def explode(copy: Path) -> Executed:
        (copy / "marker").write_text("x")
        raise RuntimeError("the runner broke")

    with pytest.raises(RuntimeError):
        run([sh("true")], tree, tmp_path, Recording(explode))
    assert len(made) == 1
    assert list(scratch.iterdir()) == []


def test_nothing_is_left_when_a_check_locks_its_copy(
    tree: Path, tmp_path: Path, scratch: Path, made: list[str]
) -> None:
    locker = sh("mkdir d && echo a > d/f && chmod 0400 d/f && chmod 0500 d")
    assert run([locker], tree, tmp_path) == {"unit": CheckOutcome.PASSED}
    assert len(made) == 1
    assert list(scratch.iterdir()) == []


def test_a_copy_that_cannot_be_made_is_an_environment_error_for_that_check_only(
    tree: Path, tmp_path: Path, scratch: Path, monkeypatch: pytest.MonkeyPatch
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
    assert os.listdir(scratch) == []
