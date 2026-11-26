import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from relay_controller.local import _Session
from relay_controller.scripted import Script, ScriptedWorker, Step, load_script
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import TaskState
from relay_store.local import LocalStore

Clock = Callable[[], datetime]
Submit = Callable[..., str]
SLICE = Path(__file__).parents[4] / "fixtures" / "handoffs" / "local-slice"
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
GOOD = load_script(SLICE / "script.json")


def scripted(script: Script = GOOD) -> Callable[[Workspace], Worker]:
    return lambda workspace: ScriptedWorker(script, workspace.commit_all)


def altered(**steps: tuple[Step, ...]) -> Script:
    return Script(tasks={**GOOD.tasks, **steps})


def write(path: str, text: str, **more: Any) -> Step:
    return Step(write={path: text}, **more)


def states(store: LocalStore, run_id: str) -> dict[str, TaskState]:
    return {task.task_id: task.state for task in store.tasks(run_id)}


def show(store: LocalStore, run_id: str, spec: str) -> str:
    repo = store.workspace(run_id) / "repo.git"
    done = subprocess.run(
        ["git", "-C", str(repo), "show", spec], capture_output=True, text=True, check=True
    )
    return done.stdout


class Planting(ScriptedWorker):
    """Plays the script, except that listed tasks commit whatever `plant` leaves in the tree."""

    def __init__(
        self,
        commit: Callable[[Path, str], str],
        plant: dict[str, Callable[[Path], None]],
    ) -> None:
        super().__init__(GOOD, commit)
        self._commit_all = commit
        self._plant = plant

    def work(self, assignment: Assignment) -> TaskResult:
        plant = self._plant.get(assignment.task.id)
        if plant is None:
            return super().work(assignment)
        plant(assignment.tree)
        return TaskResult(
            status=ResultStatus.CANDIDATE,
            summary="planted",
            candidate_commit=self._commit_all(assignment.tree, "planted"),
            artifacts=(),
            checks_claimed=(),
            uncertainties=(),
            proposed_decisions=(),
            next_context="",
        )


def planting(**plant: Callable[[Path], None]) -> Callable[[Workspace], Worker]:
    return lambda workspace: Planting(workspace.commit_all, plant)


def stop_at(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    def stop(self: _Session, *args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(_Session, name, stop)
