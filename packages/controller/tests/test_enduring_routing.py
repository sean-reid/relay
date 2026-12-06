"""Which outcomes back off in the enduring mode, and what a failing notifier does."""

import errno
from pathlib import Path
from typing import Any

import pytest
from enduring_support import HOUR2, Heard, api, default_limits, go
from question_support import ASK, WRONG, Ticking
from slice_support import GOOD, OWNER, Submit, altered, scripted

from bundle_fixture import seam
from relay_controller.candidate_scan import CandidateScan
from relay_controller.enduring import backoff, not_before
from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.results import TaskResult
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore

CRASH = Step(crash=True)
SECOND = GOOD.tasks["api"][0]


def immediate_limits(run: dict[str, Any]) -> None:
    run["execution"].update(max_infrastructure_retries=0, deadline_hours=720)


def other_limits(run: dict[str, Any]) -> None:
    run["execution"].update(max_infrastructure_retries=0, deadline_hours=700)


def test_a_semantic_retry_after_infrastructure_failures_starts_at_once(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    script = altered(api=(CRASH, WRONG, *GOOD.tasks["api"]))
    assert go(store, run_id, clock, script, enduring=True).state is RunState.RUNNING
    clock.wait(HOUR2)
    run = go(store, run_id, clock, script, enduring=True)
    assert run.state is RunState.PUBLISHING
    found = api(store, run_id)
    assert (found.attempts, found.infrastructure_retries) == (3, 1)


def test_an_infrastructure_failure_after_a_semantic_retry_backs_off_again(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    script = altered(api=(CRASH, WRONG, CRASH, *GOOD.tasks["api"]))
    go(store, run_id, clock, script, enduring=True)
    clock.wait(HOUR2)
    run = go(store, run_id, clock, script, enduring=True)
    assert run.state is RunState.RUNNING
    waiting = api(store, run_id)
    assert (waiting.state, waiting.attempts, waiting.infrastructure_retries) == (
        TaskState.READY,
        3,
        2,
    )
    assert not_before(waiting, store.attempts(run_id, "api")) == waiting.updated_at + backoff(2)
    clock.wait(HOUR2)
    assert go(store, run_id, clock, script, enduring=True).state is RunState.PUBLISHING


def test_a_task_resumed_after_an_answer_starts_at_once(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    script = altered(api=(CRASH, ASK, *GOOD.tasks["api"]))
    go(store, run_id, clock, script, enduring=True)
    clock.wait(HOUR2)
    assert go(store, run_id, clock, script, enduring=True).state is RunState.NEEDS_INPUT
    (question,) = store.questions(run_id)
    store.answer_question(question, "The brief", OWNER, clock())
    run = go(store, run_id, clock, script, enduring=True)
    assert run.state is RunState.PUBLISHING
    assert api(store, run_id).infrastructure_retries == 1


def test_checks_that_cannot_run_block_the_task_by_default_and_retry_when_enduring(
    store: LocalStore, submit_slice: Submit, tmp_path: Path
) -> None:
    scan = CandidateScan((str(tmp_path / "absent"),))
    default_id = submit_slice()
    blocked = carry(*seam(store), default_id, scripted(), Ticking(), candidate_scan=scan)
    assert blocked.state is RunState.NEEDS_INPUT

    run_id, clock = submit_slice(default_limits), Ticking()
    heard = Heard()
    for _ in range(3):
        clock.wait(HOUR2)
        run = go(store, run_id, clock, enduring=True, notifier=heard, candidate_scan=scan)
        assert run.state is RunState.RUNNING
    found = api(store, run_id)
    assert (found.state, found.infrastructure_retries) == (TaskState.READY, 3)
    assert store.questions(run_id) == ()
    attempts = store.attempts(run_id, "api")
    assert {a.failure_category for a in attempts} == {FailureCategory.INFRASTRUCTURE}
    assert sorted((n.task_id, n.count) for n in heard.notices) == [("api", 3)]


class Failing(ScriptedWorker):
    def __init__(self, workspace: Workspace, how: str, clock: Ticking) -> None:
        super().__init__(altered(api=(SECOND, SECOND)), workspace.commit_all)
        self.how, self.clock = how, clock

    def work(self, assignment: Assignment) -> TaskResult:
        if assignment.task.id == "api" and assignment.number == 1:
            if self.how == "error":
                raise OSError(errno.ENOSPC, "No space left on device")
            self.clock.wait(HOUR2)
        return super().work(assignment)


@pytest.mark.parametrize(
    ("how", "state", "category"),
    [
        ("error", AttemptState.CRASHED, FailureCategory.INFRASTRUCTURE),
        ("fence", AttemptState.FENCED, FailureCategory.TIMEOUT),
    ],
)
def test_a_worker_error_and_a_fenced_attempt_retry_instead_of_failing(
    store: LocalStore,
    submit_slice: Submit,
    how: str,
    state: AttemptState,
    category: FailureCategory,
) -> None:
    clock, heard = Ticking(), Heard()

    def run(enduring: bool, run_id: str) -> Any:
        return carry(
            *seam(store),
            run_id,
            lambda workspace: Failing(workspace, how, clock),
            clock,
            enduring=enduring,
            notifier=heard,
        )

    failed_id = submit_slice(immediate_limits)
    assert run(False, failed_id).state is RunState.INCOMPLETE
    assert api(store, failed_id).state is TaskState.FAILED

    run_id = submit_slice(other_limits)
    assert run(True, run_id).state is RunState.RUNNING
    waiting = api(store, run_id)
    assert (waiting.state, waiting.infrastructure_retries) == (TaskState.READY, 1)
    (first,) = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (state, category)
    assert not_before(waiting, (first,)) == waiting.updated_at + backoff(1)
    assert [(n.task_id, n.count) for n in heard.notices] == [("api", 1)]
    clock.wait(HOUR2)
    assert run(True, run_id).state is RunState.PUBLISHING


class Raising:
    def notify(self, notice: Any) -> None:
        raise RuntimeError("the secret detail")


def test_a_notifier_that_raises_does_not_stop_the_carry_and_its_text_is_not_printed(
    store: LocalStore, submit_slice: Submit, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id, clock = submit_slice(default_limits), Ticking()
    script = altered(api=(CRASH, CRASH, CRASH, *GOOD.tasks["api"]))
    for _ in range(4):
        clock.wait(HOUR2)
        run = go(store, run_id, clock, script, enduring=True, notifier=Raising())
    assert run.state is RunState.PUBLISHING
    printed = capsys.readouterr().err
    assert "the notice for api was not delivered (RuntimeError)" in printed
    assert "secret detail" not in printed
