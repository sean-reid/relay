"""The owner answers through the real API, and the controller on the same backend goes on.

Both halves run over the same DynamoDB Local table and the same S3 bucket; nothing stands in
for the store between them.
"""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from idp_fixture import FakeIdp
from question_support import ASK, WRONG, attempts_of
from slice_support import GOOD, altered, init_repo, scripted, submit_slice_to

from api_server import call
from relay_controller.local import carry
from relay_controller.scripted import Script
from relay_domain.questions import STOP
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_store.backend import Backend
from repo_fixture import isolated_git

pytestmark = pytest.mark.docker

START = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
ASKING = altered(api=(ASK, *GOOD.tasks["api"]))
STUCK = altered(api=(WRONG, WRONG, *GOOD.tasks["api"]))


class Worked:
    def __init__(self, cloud: Backend, run_id: str, api: str, idp: FakeIdp) -> None:
        self.cloud, self.run_id, self.api, self.idp = cloud, run_id, api, idp
        self.ticks = iter(range(100_000))

    def clock(self) -> datetime:
        return START + timedelta(seconds=next(self.ticks))

    def carry(self, script: Script) -> RunRecord:
        return carry(
            self.cloud.records,
            self.cloud.inputs,
            self.cloud.scratch,
            self.run_id,
            scripted(script),
            self.clock,
            evidence=self.cloud.evidence,
        )

    def waiting(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = call(self.api, self.idp, "GET", "/questions").json()["items"]
        return found

    def answer(self, item: dict[str, Any], text: str) -> Any:
        question = item["question"]
        path = f"/runs/{self.run_id}/questions/{question['question_id']}/answer"
        body = {"answer": text, "expected_version": question["version"]}
        return call(self.api, self.idp, "POST", path, json=body)

    def detail(self) -> dict[str, Any]:
        found: dict[str, Any] = call(self.api, self.idp, "GET", f"/runs/{self.run_id}").json()
        return found


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


@pytest.fixture
def worked(
    cloud: Backend,
    api: str,
    idp: FakeIdp,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Callable[[dict[str, Any]], None] | None], Worked]:
    def start(manifest: Callable[[dict[str, Any]], None] | None = None) -> Worked:
        repo = init_repo(tmp_path / "project")
        run_id = submit_slice_to(repo, cloud.records, cloud.inputs, manifest)
        return Worked(cloud, run_id, api, idp)

    return start


def test_an_answer_over_http_lets_the_controller_finish_the_run(
    worked: Callable[..., Worked],
) -> None:
    run = worked()
    assert run.carry(ASKING).state is RunState.NEEDS_INPUT
    (item,) = run.waiting()
    assert item["run"]["run_id"] == run.run_id
    assert item["run"]["state"] == "needs_input"
    assert item["question"]["choices"] == ["The check", "The brief", STOP]

    done = run.answer(item, "The brief")
    assert done.status_code == 200, done.text
    assert done.json()["drops"] is False
    assert run.waiting() == []
    assert run.detail()["run"]["state"] == "needs_input"
    summary = call(run.api, run.idp, "GET", "/runs?limit=5").json()["items"][0]["summary"]
    assert summary["blocker"] != item["question"]["text"]

    assert run.carry(ASKING).state is RunState.PUBLISHING
    shown = run.detail()
    assert shown["run"]["state"] == "publishing"
    (question,) = shown["questions"]
    assert (question["answer"], question["state"]) == ("The brief", "answered")
    attempts = run.cloud.records.attempts(run.run_id, "api")
    assert [(a.number, a.state.value) for a in attempts] == [(1, "rejected"), (2, "accepted")]


def test_the_stop_choice_over_http_fails_the_task_when_the_run_is_next_worked(
    worked: Callable[..., Worked],
) -> None:
    run = worked(attempts_of(4))
    assert run.carry(STUCK).state is RunState.NEEDS_INPUT
    (item,) = run.waiting()
    assert item["question"]["asked_by"] == "controller"
    assert item["question"]["choices"] == ["Try again", STOP]

    done = run.answer(item, STOP)
    assert done.status_code == 200, done.text
    assert done.json()["drops"] is True
    assert {t.task_id: t.state for t in run.cloud.records.tasks(run.run_id)}["api"] is not (
        TaskState.FAILED
    )

    assert run.carry(STUCK).state is RunState.INCOMPLETE
    states = {t.task_id: t.state for t in run.cloud.records.tasks(run.run_id)}
    assert states["api"] is TaskState.FAILED
    assert run.detail()["questions"][0]["answer"] == STOP


def test_any_other_answer_goes_on_to_the_next_attempt(worked: Callable[..., Worked]) -> None:
    run = worked(attempts_of(4))
    assert run.carry(STUCK).state is RunState.NEEDS_INPUT
    (item,) = run.waiting()
    done = run.answer(item, "Try again")
    assert done.json()["drops"] is False
    assert run.carry(STUCK).state is RunState.PUBLISHING
