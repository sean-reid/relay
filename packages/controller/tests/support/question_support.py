"""Shared setup for the tests of runs that ask their owner."""

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from slice_support import GOOD, OWNER, T0, altered, submit_slice_to, write

from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.questions import AskedQuestion, Question, QuestionKind
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.runs import RunRecord
from relay_domain.states import TaskState
from relay_store.backend import Backend, file_backend
from repo_fixture import Repo

ASKED = AskedQuestion(
    kind=QuestionKind.CONFLICT,
    text="The check wants reach in the notes and the brief wants none. Which wins?",
    choices=("The check", "The brief"),
)
ASK = Step(
    status=ResultStatus.BLOCKED, summary="the check and the brief disagree", questions=(ASKED,)
)
WRONG = write("src/api.txt", "nothing useful\n", next_context="I tried the plain wording")
MANY_ATTEMPTS = 4


class Ticking:
    """A clock that moves a second per reading and can be pushed forward."""

    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now

    def wait(self, delta: timedelta) -> None:
        self.now += delta


class Recording(ScriptedWorker):
    def __init__(self, script: Script, workspace: Workspace, seen: list[Assignment]) -> None:
        super().__init__(script, workspace.commit_all)
        self.seen = seen

    def work(self, assignment: Assignment) -> TaskResult:
        self.seen.append(assignment)
        return super().work(assignment)


def recording(script: Script, seen: list[Assignment]) -> Callable[[Workspace], Worker]:
    return lambda workspace: Recording(script, workspace, seen)


@pytest.fixture(params=["file", "cloud"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    if request.param == "file":
        return file_backend(tmp_path / "store")
    chosen: Backend = request.getfixturevalue("cloud")
    return chosen


def attempts_of(limit: int, wait_hours: int | None = None) -> Callable[[dict[str, Any]], None]:
    def change(run: dict[str, Any]) -> None:
        run["execution"]["max_semantic_attempts_per_task"] = limit
        if wait_hours is not None:
            run["schema_version"] = "1.3"
            run["execution"]["answer_default_hours"] = wait_hours

    return change


def two_api_checks(run: dict[str, Any]) -> None:
    attempts_of(MANY_ATTEMPTS)(run)
    run["tasks"][0]["acceptance_checks"].append("api-has-more")


def with_second_api_check(checks: dict[str, Any]) -> None:
    checks["checks"].append(
        {
            "id": "api-has-more",
            "adapter": "command",
            "version": 1,
            "environment": "shell@project",
            "argv": ["grep", "-q", "more", "src/api.txt"],
            "timeout_seconds": 30,
        }
    )


class Slice:
    def __init__(
        self,
        backend: Backend,
        repo: Repo,
        clock: Callable[[], datetime],
        limit: int = MANY_ATTEMPTS,
        wait_hours: int | None = None,
    ) -> None:
        self.backend, self.clock = backend, clock
        self.seen: list[Assignment] = []
        self.run_id = submit_slice_to(
            repo, backend.records, backend.inputs, attempts_of(limit, wait_hours)
        )

    def carry(self, script: Script) -> RunRecord:
        return carry(
            self.backend.records,
            self.backend.inputs,
            self.backend.scratch,
            self.run_id,
            recording(script, self.seen),
            self.clock,
            evidence=self.backend.evidence,
        )

    @property
    def questions(self) -> tuple[Question, ...]:
        return self.backend.records.questions(self.run_id)

    def states(self) -> dict[str, TaskState]:
        return {t.task_id: t.state for t in self.backend.records.tasks(self.run_id)}

    def answer(self, text: str, index: int = 0) -> Question:
        asked = self.questions[index]
        return self.backend.records.answer_question(asked, text, OWNER, self.clock())


@pytest.fixture
def slice_run(backend: Backend, repo: Repo) -> Slice:
    return Slice(backend, repo, Ticking())


def asking(**steps: tuple[Step, ...]) -> Script:
    return altered(api=(ASK, *GOOD.tasks["api"]), **steps)
