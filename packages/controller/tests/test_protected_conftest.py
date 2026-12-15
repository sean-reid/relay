"""A conftest.py a task adds at any depth is protected, and the worker is told before it tries."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from protected_support import protecting, refused
from slice_support import Clock, Planting, Submit

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.results import TaskResult
from relay_store.local import LocalStore

DEFAULTS = ("**/conftest.py", "pyproject.toml")


class Telling(Planting):
    """A planting worker that keeps the assignments it was given."""

    def __init__(self, commit: Callable[[Path, str], str], plant: Callable[[Path], None]) -> None:
        super().__init__(commit, {"api": plant})
        self.assignments: list[Assignment] = []

    def work(self, assignment: Assignment) -> TaskResult:
        self.assignments.append(assignment)
        return super().work(assignment)


RUNS_EVERY_CONFTEST = (
    "for f in $(find . -name conftest.py); do python3 $f || exit 1; done; grep -q reach src/api.txt"
)


def add(path: str, marker: Path) -> Callable[[Path], None]:
    def plant(tree: Path) -> None:
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(f"open({str(marker)!r}, 'w').close()\n")

    return plant


def runs_conftests(index: int, *globs: str) -> Callable[[dict[str, Any]], None]:
    """Protect `globs` with check `index`, and have check 0 run every conftest.py it finds."""

    def alter(checks: dict[str, Any]) -> None:
        protecting(index, *globs)(checks)
        checks["checks"][0]["argv"] = ["sh", "-c", RUNS_EVERY_CONFTEST]

    return alter


@pytest.mark.parametrize("path", ["src/conftest.py", "src/pkg/deep/conftest.py"])
def test_a_conftest_added_at_any_depth_is_told_and_then_refused(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path, path: str
) -> None:
    run_id = submit_slice(acceptance=runs_conftests(0, *DEFAULTS))
    told: list[Telling] = []

    def make(workspace: Workspace) -> Worker:
        told.append(Telling(workspace.commit_all, add(path, tmp_path / "ran")))
        return told[0]

    carry(*seam(store), run_id, make, clock)
    assert told[0].assignments[0].protected == ("**/conftest.py",)
    assert refused(store, run_id) == f"{path} is protected by check api-has-reach"
    assert not (tmp_path / "ran").exists()


def test_without_the_pattern_the_same_conftest_reaches_the_checks(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    run_id = submit_slice(acceptance=runs_conftests(0, "pyproject.toml"))
    told: list[Telling] = []

    def make(workspace: Workspace) -> Worker:
        told.append(Telling(workspace.commit_all, add("src/conftest.py", tmp_path / "ran")))
        return told[0]

    carry(*seam(store), run_id, make, clock)
    assert told[0].assignments[0].protected == ()
    first, *_ = store.attempts(run_id, "api")
    assert first.checks
    assert (tmp_path / "ran").exists()


def test_a_path_another_task_protects_is_told_and_refused(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    run_id = submit_slice(acceptance=runs_conftests(1, "**/conftest.py"))
    told: list[Telling] = []

    def make(workspace: Workspace) -> Worker:
        told.append(Telling(workspace.commit_all, add("src/conftest.py", tmp_path / "ran")))
        return told[0]

    carry(*seam(store), run_id, make, clock)
    api = next(a for a in told[0].assignments if a.task.id == "api")
    assert api.protected == ("**/conftest.py",)
    assert refused(store, run_id) == "src/conftest.py is protected by check cli-present"
    assert not (tmp_path / "ran").exists()
