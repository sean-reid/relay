import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from slice_support import (
    GOOD,
    SLICE,
    T0,
    Clock,
    Submit,
    altered,
    scripted,
    states,
    stop_at,
    write,
)

from bundle_fixture import seam
from relay_controller.identity import CommitIdentity
from relay_controller.local import ControllerError, _Session, carry, run_branch
from relay_controller.main import main
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.questions import AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_domain.tasks import TaskRecord
from relay_store import journal
from relay_store.local import LocalStore


def test_an_interrupted_run_is_picked_up_from_its_records(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    class Interrupted(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.task.id == "cli":
                raise KeyboardInterrupt
            return super().work(assignment)

    run_id = submit_slice()
    with pytest.raises(KeyboardInterrupt):
        carry(*seam(store), run_id, lambda w: Interrupted(GOOD, w.commit_all), clock)
    assert store.run(run_id).state is RunState.RUNNING
    assert states(store, run_id)["cli"] is TaskState.RUNNING

    again = altered(cli=(Step(), *GOOD.tasks["cli"]))
    run = carry(*seam(store), run_id, scripted(again), clock)
    assert run.state is RunState.PUBLISHING
    first, second = store.attempts(run_id, "cli")
    assert first.state is AttemptState.CRASHED
    assert second.state is AttemptState.ACCEPTED
    assert len(store.attempts(run_id, "api")) == 1


def test_an_attempt_accepted_before_the_stop_keeps_its_checks(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = submit_slice()
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_accept_task")
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, scripted(), clock)
    (open_attempt,) = store.attempts(run_id, "api")
    assert open_attempt.state is AttemptState.ACCEPTED
    assert open_attempt.checks[0].outcome is CheckOutcome.PASSED

    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    (attempt,) = store.attempts(run_id, "api")
    assert attempt == open_attempt.model_copy(update={"version": attempt.version})
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.attempt_id for step in candidate.integrated] == ["api-1", "cli-1", "guide-1"]


def test_an_attempt_accepted_but_not_integrated_is_integrated_on_resume(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = submit_slice()
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_integrate")
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, scripted(), clock)
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert candidate.integrated == ()

    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.attempt_id for step in candidate.integrated] == ["api-1", "cli-1", "guide-1"]
    assert len(store.attempts(run_id, "api")) == 1
    workspace = Workspace(store.scratch.workspace(run_id), run.submitted_at)
    assert workspace.ref(run_branch(run_id)) == candidate.head


def test_a_rejection_left_unsettled_is_counted_as_a_rejection(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = altered(api=(write("src/api.txt", "no such word\n"), *GOOD.tasks["api"]))
    run_id = submit_slice()
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_retry_semantic")
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, scripted(script), clock)
    assert states(store, run_id)["api"] is TaskState.VERIFYING

    run = carry(*seam(store), run_id, scripted(script), clock)
    assert run.state is RunState.PUBLISHING
    (task,) = [task for task in store.tasks(run_id) if task.task_id == "api"]
    assert (task.attempts, task.semantic_attempts, task.infrastructure_retries) == (2, 1, 0)


def test_a_block_left_unsettled_stays_blocked(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = Step(
        status=ResultStatus.BLOCKED,
        summary="which spelling of reach?",
        questions=(
            AskedQuestion(
                kind=QuestionKind.OTHER, text="Which spelling?", choices=("reach", "reaches")
            ),
        ),
    )
    script = altered(api=(blocked, *GOOD.tasks["api"]))
    run_id = submit_slice()
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_block")
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, scripted(script), clock)

    run = carry(*seam(store), run_id, scripted(script), clock)
    assert run.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert len(store.attempts(run_id, "api")) == 1


def test_an_old_rejection_is_not_counted_again_when_a_later_claim_has_no_attempt(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    class Interrupted(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.task.id == "api" and assignment.number == 2:
                raise KeyboardInterrupt
            return super().work(assignment)

    bad = write("src/api.txt", "no such word\n")
    script = altered(api=(bad, bad, *GOOD.tasks["api"]))
    run_id = submit_slice()
    with pytest.raises(KeyboardInterrupt):
        carry(*seam(store), run_id, lambda w: Interrupted(script, w.commit_all), clock)
    second = store.scratch.run_directory(run_id) / "tasks/api/attempts/2"
    shutil.rmtree(second)

    run = carry(*seam(store), run_id, scripted(script), clock)
    assert run.state is RunState.PUBLISHING
    (task,) = [task for task in store.tasks(run_id) if task.task_id == "api"]
    assert (task.semantic_attempts, task.infrastructure_retries) == (1, 1)


def test_a_submitted_attempt_that_was_never_judged_is_checked_on_resume(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = altered(api=(*GOOD.tasks["api"], *GOOD.tasks["api"]))
    run_id = submit_slice()
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_judge")
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, scripted(script), clock)
    (open_attempt,) = store.attempts(run_id, "api")
    assert open_attempt.state is AttemptState.SUBMITTED
    assert open_attempt.result is not None
    assert not open_attempt.result.budget_spent
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert candidate.integrated == ()

    run = carry(*seam(store), run_id, scripted(script), clock)
    assert run.state is RunState.PUBLISHING
    (only,) = store.attempts(run_id, "api")
    assert only.state is AttemptState.ACCEPTED
    assert only.result == open_attempt.result
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert (task.attempts, task.infrastructure_retries) == (1, 0)


def test_an_attempt_left_claimed_is_settled_as_crashed_on_resume(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    move = _Session._move

    def refuse_to_start(self: _Session, record: Any, target: Any, *args: Any, **kw: Any) -> Any:
        if target is AttemptState.RUNNING:
            raise KeyboardInterrupt
        return move(self, record, target, *args, **kw)

    script = altered(api=(*GOOD.tasks["api"], *GOOD.tasks["api"]))
    run_id = submit_slice()
    with monkeypatch.context() as stopped:
        stopped.setattr(_Session, "_move", refuse_to_start)
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, scripted(script), clock)
    (open_attempt,) = store.attempts(run_id, "api")
    assert open_attempt.state is AttemptState.CLAIMED

    run = carry(*seam(store), run_id, scripted(script), clock)
    assert run.state is RunState.PUBLISHING
    first, second = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.CRASHED,
        FailureCategory.INFRASTRUCTURE,
    )
    assert second.state is AttemptState.ACCEPTED


def test_dependencies_whose_commits_conflict_block_the_task_that_needs_both(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt = _Session._attempt

    def stop_at_guide(self: _Session, record: TaskRecord) -> None:
        if record.task_id == "guide":
            raise KeyboardInterrupt
        attempt(self, record)

    run_id = submit_slice()
    with monkeypatch.context() as stopped:
        stopped.setattr(_Session, "_attempt", stop_at_guide)
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, scripted(), clock)
    assert states(store, run_id)["guide"] is TaskState.READY

    run = store.run(run_id)
    workspace = Workspace(store.scratch.workspace(run_id), run.submitted_at)
    other = workspace.checkout(run.source_commit, "other")
    (other / "src").mkdir(exist_ok=True)
    (other / "src" / "api.txt").write_text("a different reach\n")
    clash = workspace.commit_all(other, "clash")
    path = store.scratch.run_directory(run_id) / "tasks" / "cli" / "task.json"
    record = json.loads(path.read_text())
    record["accepted_commit"] = clash
    path.write_text(json.dumps(record))

    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["guide"] is TaskState.BLOCKED
    (guide,) = [task for task in store.tasks(run_id) if task.task_id == "guide"]
    assert guide.blocker == "its dependencies conflict with each other"
    assert store.attempts(run_id, "guide") == ()


def test_a_second_controller_on_the_same_run_is_refused(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    run_id = submit_slice()
    refused: list[str] = []
    exits: list[int] = []

    class Rival(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            try:
                carry(*seam(store), run_id, scripted(), clock)
            except ControllerError as error:
                refused.append(str(error))
            where = ["--store", str(store.root), "--script", str(SLICE / "script.json")]
            exits.append(main(["run", run_id, *where]))
            return super().work(assignment)

    run = carry(*seam(store), run_id, lambda w: Rival(GOOD, w.commit_all), clock)
    assert run.state is RunState.PUBLISHING
    message = f"run {run_id} is already being carried"
    assert set(refused) == {message}
    assert set(exits) == {2}
    assert message in capsys.readouterr().err
    assert carry(*seam(store), run_id, scripted(), clock) == run


def test_an_integration_built_on_a_head_that_has_moved_is_refused(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = _Session._merged

    def elsewhere(self: _Session, task_id: str, candidate: str) -> Any:
        result = merged(self, task_id, candidate)
        assert result is not None
        current = self._candidate()
        self.records.save_candidate(current.model_copy(update={"head": result.head}))
        return result

    run_id = submit_slice()
    monkeypatch.setattr(_Session, "_merged", elsewhere)
    with pytest.raises(ControllerError, match="the run branch moved from"):
        carry(*seam(store), run_id, scripted(), clock)
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert candidate.integrated == ()


def test_a_lease_that_runs_out_while_the_worker_works_fences_the_attempt(
    store: LocalStore, submit_slice: Submit
) -> None:
    ticks = iter(range(100_000))
    skew = [timedelta(0)]

    def clock() -> datetime:
        return T0 + skew[0] + timedelta(seconds=next(ticks))

    class Slow(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.task.id == "api" and assignment.number == 1:
                skew[0] = timedelta(hours=2)
            return super().work(assignment)

    script = altered(api=(*GOOD.tasks["api"], *GOOD.tasks["api"]))
    run_id = submit_slice()
    run = carry(*seam(store), run_id, lambda w: Slow(script, w.commit_all), clock)
    assert run.state is RunState.PUBLISHING
    first, second = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (AttemptState.FENCED, FailureCategory.TIMEOUT)
    assert "lease expired" in first.detail
    assert second.state is AttemptState.ACCEPTED
    assert second.fencing_token == first.fencing_token + 1
    (task,) = [task for task in store.tasks(run_id) if task.task_id == "api"]
    assert (task.semantic_attempts, task.infrastructure_retries) == (0, 1)


@pytest.mark.parametrize("stop", ["write_pending", "append_event", "replace_record"])
def test_a_move_cut_short_inside_the_store_is_finished_by_the_next_carry(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    original = getattr(journal, stop)

    def stopping(*args: Any) -> None:
        original(*args)
        record_or_event = args[-1]
        if getattr(record_or_event, "new_state", None) == "accepted" or (
            getattr(record_or_event, "state", None) is AttemptState.ACCEPTED
        ):
            raise KeyboardInterrupt

    run_id = submit_slice()
    with monkeypatch.context() as stopped:
        stopped.setattr(journal, stop, stopping)
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, scripted(), clock)

    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    by_entity: dict[tuple[str, str | None, str | None], list[int]] = {}
    for event in store.events(run_id):
        key = (event.entity.value, event.task_id, event.attempt_id)
        by_entity.setdefault(key, []).append(event.new_version)
    assert all(versions == list(range(1, len(versions) + 1)) for versions in by_entity.values())
    assert len(store.attempts(run_id, "api")) == 1


def test_a_resume_under_another_identity_says_so_once(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Interrupted(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.task.id == "cli":
                raise KeyboardInterrupt
            return super().work(assignment)

    bot = CommitIdentity.parse("examplebot[bot] <12345+examplebot[bot]@users.noreply.github.com>")
    run_id = submit_slice()
    with pytest.raises(KeyboardInterrupt):
        carry(*seam(store), run_id, lambda w: Interrupted(GOOD, w.commit_all), clock)
    assert capsys.readouterr().err == ""

    again = altered(cli=(Step(), *GOOD.tasks["cli"]))
    run = carry(*seam(store), run_id, scripted(again), clock, identity=bot)
    assert run.state is RunState.PUBLISHING
    err = capsys.readouterr().err.splitlines()
    assert err == [
        f"run {run_id}: commits so far are by relay <relay@localhost.invalid>, "
        f"new ones will be by {bot}"
    ]
    workspace = Workspace(store.scratch.workspace(run_id), run.submitted_at)
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert workspace.author(candidate.head) == str(bot)
