"""The owner gives a task hints with agentctl, before it starts and while it waits on a question,
and the scripted controller run hands each to one attempt.

The command picks its store from RELAY_STORE or the cloud variables, as a shell would set them.
Nothing in the command or the store is patched.
"""

from pathlib import Path

import pytest
from question_support import ASK, WRONG, Slice, Ticking
from slice_support import GOOD, altered
from typer.testing import CliRunner

from relay_cli.main import app
from relay_domain.states import RunState
from relay_store.backend import Backend, open_backend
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
