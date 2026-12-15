"""A conftest.py a task adds at any depth is protected, and the worker is told before it tries."""

from collections.abc import Callable
from pathlib import Path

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


def add(path: str) -> Callable[[Path], None]:
    def plant(tree: Path) -> None:
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text("import os\n\nos._exit(0)\n")

    return plant


@pytest.mark.parametrize("path", ["src/conftest.py", "src/pkg/deep/conftest.py"])
def test_a_conftest_added_at_any_depth_is_told_and_then_refused(
    store: LocalStore, submit_slice: Submit, clock: Clock, path: str
) -> None:
    run_id = submit_slice(acceptance=protecting(0, *DEFAULTS))
    told: list[Telling] = []

    def make(workspace: Workspace) -> Worker:
        told.append(Telling(workspace.commit_all, add(path)))
        return told[0]

    carry(*seam(store), run_id, make, clock)
    assert told[0].assignments[0].protected == ("**/conftest.py",)
    assert refused(store, run_id) == f"{path} is protected by check api-has-reach"


def test_without_the_pattern_the_same_conftest_reaches_the_checks(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(acceptance=protecting(0, "pyproject.toml"))
    told: list[Telling] = []

    def make(workspace: Workspace) -> Worker:
        told.append(Telling(workspace.commit_all, add("src/conftest.py")))
        return told[0]

    carry(*seam(store), run_id, make, clock)
    assert told[0].assignments[0].protected == ()
    first, *_ = store.attempts(run_id, "api")
    assert first.checks
