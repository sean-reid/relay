"""The owner gives a task hints with agentctl, before it starts and while it waits on a question,
and the scripted controller run hands each to one attempt.

The command picks its store from RELAY_STORE or the cloud variables, as a shell would set them.
Nothing in the command or the store is patched.
"""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pytest
from question_support import ASK, WRONG, Slice, Ticking
from slice_support import GOOD, altered
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.worker import Assignment, AttemptHeldError
from relay_controller.workspace import Workspace
from relay_domain.hints import Hint
from relay_domain.results import TaskResult
from relay_domain.states import RunState
from relay_store.backend import Backend, open_backend
from relay_store.errors import StoreUnavailableError
from relay_store.records import Records
from repo_fixture import Repo

FIRST = "the bug is in the lexer, not the parser"
SECOND = "the lemma you need is Nat.add_comm"


@pytest.fixture(params=["file", "cloud"])
def backend(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Backend:
    if request.param == "file":
        monkeypatch.setenv("RELAY_STORE", str(tmp_path / "store"))
        return open_backend(None)
    environment: dict[str, str] = request.getfixturevalue("cloud_environment")
    return open_backend(None, environment)


def hint(run_id: str, text: str, task: str = "api") -> tuple[int, str]:
    done = CliRunner().invoke(app, ["hint", run_id[:8], task, text])
    return done.exit_code, done.output


def test_each_hint_reaches_one_attempt_and_the_task_history_says_when(
    backend: Backend, repo: Repo
) -> None:
    slice_run = Slice(backend, repo, Ticking())
    code, said = hint(slice_run.run_id, FIRST)
    assert (code, said.startswith("hint h-")) == (0, True)

    script = altered(api=(ASK, WRONG, *GOOD.tasks["api"]))
    assert slice_run.carry(script).state is RunState.NEEDS_INPUT
    assert hint(slice_run.run_id, SECOND)[0] == 0
    slice_run.answer("The brief")
    assert slice_run.carry(script).state is RunState.PUBLISHING

    api = [a for a in slice_run.seen if a.task.id == "api"]
    assert [(a.number, a.hints) for a in api] == [(1, (FIRST,)), (2, (SECOND,)), (3, ())]
    assert all(a.hints == () for a in slice_run.seen if a.task.id != "api")

    first, second = backend.records.hints(slice_run.run_id)
    assert (first.text, first.delivered_to, second.text, second.delivered_to) == (
        FIRST,
        "api-1",
        SECOND,
        "api-2",
    )
    assert first.given_by.kind.value == "owner"
    assert first.delivered_at is not None
    assert second.delivered_at is not None
    assert first.delivered_at < second.delivered_at


def test_a_hint_given_between_attempts_is_not_delivered_twice(backend: Backend, repo: Repo) -> None:
    slice_run = Slice(backend, repo, Ticking())
    script = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))
    assert hint(slice_run.run_id, FIRST)[0] == 0
    slice_run.carry(script)
    slice_run.carry(script)
    delivered = [a.number for a in slice_run.seen if a.task.id == "api" and a.hints]
    assert delivered == [1]
    (stored,) = backend.records.hints(slice_run.run_id)
    assert stored.delivered_to == "api-1"


class Holding(ScriptedWorker):
    """Plays the script, but the first attempt of every task is held back before it starts."""

    def __init__(self, script: Script, workspace: Workspace, seen: list[Assignment]) -> None:
        super().__init__(script, workspace.commit_all)
        self.seen = seen

    def work(self, assignment: Assignment) -> TaskResult:
        self.seen.append(assignment)
        if assignment.number == 1:
            raise AttemptHeldError("the sandbox is not ready")
        return super().work(assignment)


class Flaky:
    """Records whose delivery of one chosen hint fails."""

    def __init__(self, records: Records, failing: str) -> None:
        self.records, self.failing = records, failing

    def __getattr__(self, name: str) -> Any:
        return getattr(self.records, name)

    def deliver_hint(self, hint: Hint, attempt_id: str, at: datetime) -> Hint | None:
        if hint.hint_id == self.failing:
            raise StoreUnavailableError("the table did not answer")
        return self.records.deliver_hint(hint, attempt_id, at)


def api_hints(slice_run: Slice) -> list[tuple[int, tuple[str, ...]]]:
    return [(a.number, a.hints) for a in slice_run.seen if a.task.id == "api"]


def test_a_crashed_attempt_does_not_use_up_the_hint(backend: Backend, repo: Repo) -> None:
    slice_run = Slice(backend, repo, Ticking())
    assert hint(slice_run.run_id, FIRST)[0] == 0
    slice_run.carry(altered(api=(Step(crash=True), *GOOD.tasks["api"])))
    assert api_hints(slice_run) == [(1, (FIRST,)), (2, (FIRST,))]
    (stored,) = backend.records.hints(slice_run.run_id)
    assert stored.delivered_to == "api-2"


def test_an_attempt_held_before_it_started_does_not_use_up_the_hint(
    backend: Backend, repo: Repo
) -> None:
    slice_run = Slice(backend, repo, Ticking())
    assert hint(slice_run.run_id, FIRST)[0] == 0
    carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        slice_run.run_id,
        lambda workspace: Holding(GOOD, workspace, slice_run.seen),
        slice_run.clock,
        evidence=backend.evidence,
    )
    assert api_hints(slice_run)[:2] == [(1, (FIRST,)), (2, (FIRST,))]
    (stored,) = backend.records.hints(slice_run.run_id)
    assert stored.delivered_to == "api-2"


def test_a_delivery_the_store_refuses_leaves_that_hint_for_the_next_attempt(
    backend: Backend, repo: Repo
) -> None:
    slice_run = Slice(backend, repo, Ticking())
    hint(slice_run.run_id, FIRST)
    hint(slice_run.run_id, SECOND)
    one, two = backend.records.hints(slice_run.run_id)
    slice_run.backend = replace(backend, records=cast(Records, Flaky(backend.records, two.hint_id)))
    script = altered(api=(WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    states = {h.hint_id: h.delivered_to for h in backend.records.hints(slice_run.run_id)}
    assert states == {one.hint_id: "api-1", two.hint_id: None}
    slice_run.backend = backend
    slice_run.carry(script)
    assert api_hints(slice_run) == [(1, (FIRST, SECOND)), (2, (SECOND,))]


def test_an_attempt_takes_ten_hints_and_the_eleventh_waits(backend: Backend, repo: Repo) -> None:
    slice_run = Slice(backend, repo, Ticking())
    for number in range(11):
        assert hint(slice_run.run_id, f"hint {number}")[0] == 0
    script = altered(api=(WRONG, *GOOD.tasks["api"]))
    slice_run.carry(script)
    slice_run.carry(script)
    assert api_hints(slice_run) == [
        (1, tuple(f"hint {n}" for n in range(10))),
        (2, ("hint 10",)),
    ]
