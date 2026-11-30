"""Shared setup for the tests of what the owner asks of a run."""

import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from slice_support import GOOD, OWNER, scripted

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.control import Wanted
from relay_domain.events import Event
from relay_domain.results import TaskResult
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, TaskState
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl

Clock = Callable[[], datetime]


class Playing(ScriptedWorker):
    """Plays the script, notes each task it starts, and runs a hook while a task is worked."""

    def __init__(
        self,
        script: Script,
        workspace: Workspace,
        seen: list[str],
        during: dict[str, Callable[[], None]],
    ) -> None:
        super().__init__(script, workspace.commit_all)
        self.seen = seen
        self.during = during

    def work(self, assignment: Assignment) -> TaskResult:
        self.seen.append(assignment.attempt_id)
        if (hook := self.during.get(assignment.task.id)) is not None:
            hook()
        return super().work(assignment)


def playing(
    seen: list[str],
    script: Script = GOOD,
    during: dict[str, Callable[[], None]] | None = None,
) -> Callable[[Workspace], Worker]:
    return lambda workspace: Playing(script, workspace, seen, during or {})


def broken(workspace: Workspace) -> Worker:
    raise RuntimeError("the worker factory was called")


def go(
    store: LocalStore,
    run_id: str,
    clock: Clock,
    make: Callable[[Workspace], Worker] | None = None,
    **options: Any,
) -> RunRecord:
    return carry(
        *seam(store),
        run_id,
        make or scripted(),
        clock,
        control=LocalControl(store),
        **options,
    )


def ask(store: LocalStore, run_id: str, wanted: Wanted, clock: Clock) -> None:
    LocalControl(store).request(run_id, wanted, OWNER, clock())


def once(store: LocalStore, run_id: str, clock: Clock, **options: Any) -> RunRecord:
    """One attempt, as the loop carries."""
    return go(store, run_id, clock, pace=lambda run: True, **options)


def task_states(store: LocalStore, run_id: str) -> dict[str, TaskState]:
    return {task.task_id: task.state for task in store.tasks(run_id)}


def run_moves(store: LocalStore, run_id: str) -> list[Event]:
    return [event for event in store.events(run_id) if event.entity.value == "run"]


def attempt_states(store: LocalStore, run_id: str) -> list[AttemptState]:
    return [
        attempt.state
        for task in store.tasks(run_id)
        for attempt in store.attempts(run_id, task.task_id)
    ]


def branch(store: LocalStore, run_id: str) -> str:
    repo: Path = store.scratch.workspace(run_id) / "repo.git"
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"refs/heads/relay/run/{run_id}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()
