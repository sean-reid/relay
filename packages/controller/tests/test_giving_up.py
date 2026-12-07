"""A worker that cannot do the task fails the attempt; only a real decision asks the owner."""

from pathlib import Path
from typing import Any

import pytest
from question_support import ASK, ASKED, Slice, Ticking, asking
from question_support import backend as backend
from question_support import slice_run as slice_run
from slice_support import GOOD, altered, init_repo, write

from relay_controller import feedback
from relay_controller.local import carry
from relay_controller.questioning import MAX_ASKS
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.session import Session
from relay_controller.worker import Assignment
from relay_domain.questions import STOP, AskedQuestion, Asker, QuestionKind
from relay_domain.results import ProposedDecision, ResultStatus, TaskResult
from relay_domain.states import AttemptState, RunState, TaskState
from relay_publish.pulltext import body
from relay_store import report
from relay_store.backend import Backend, file_backend
from repo_fixture import Repo

STUCK = AskedQuestion(kind=QuestionKind.STUCK, text="I cannot find a proof. Keep working?")
GIVE_UP = Step(
    status=ResultStatus.BLOCKED,
    summary="I could not find a proof after trying induction",
    next_context="Induction on the length stalls",
    questions=(STUCK,),
)
SCOPE = ProposedDecision(
    summary="Also rewrite the notes format",
    rationale="The reach lines read better as a table",
    changes_scope=True,
    changes_theorem_meaning=False,
    changes_budget=False,
)


def api_record(run: Slice) -> Any:
    (task,) = [t for t in run.backend.records.tasks(run.run_id) if t.task_id == "api"]
    return task


def test_a_stuck_question_without_choices_is_a_counted_failed_attempt(slice_run: Slice) -> None:
    script = altered(api=(GIVE_UP, *GOOD.tasks["api"]))
    run = slice_run.carry(script)
    assert run.state is RunState.PUBLISHING
    assert slice_run.questions == ()
    task = api_record(slice_run)
    assert (task.attempts, task.semantic_attempts) == (2, 1)
    first, _ = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert first.state is AttemptState.REJECTED
    assert not feedback.asked(first)
    assert "I could not find a proof after trying induction" in first.detail
    assert "Keep working?" in first.detail
    second = [a for a in slice_run.seen if a.task.id == "api"][1]
    assert second.notes == ("Induction on the length stalls",)
    (entry,) = second.feedback
    assert entry.attempt == 1
    assert "I could not find a proof after trying induction" in entry.lines[0]
    assert any("Keep working?" in line for line in entry.lines)


def test_a_stuck_question_with_choices_is_still_not_a_decision(slice_run: Slice) -> None:
    keep = AskedQuestion(
        kind=QuestionKind.STUCK, text="Keep going or stop?", choices=("Keep going", "Stop")
    )
    step = Step(status=ResultStatus.BLOCKED, summary="I am stuck", questions=(keep,))
    run = slice_run.carry(altered(api=(step, *GOOD.tasks["api"])))
    assert run.state is RunState.PUBLISHING
    assert slice_run.questions == ()


def test_a_conflict_with_two_choices_asks_the_owner(slice_run: Slice) -> None:
    run = slice_run.carry(asking())
    assert run.state is RunState.NEEDS_INPUT
    (question,) = slice_run.questions
    assert (question.kind, question.asked_by) == (QuestionKind.CONFLICT, Asker.WORKER)
    assert (api_record(slice_run).attempts, api_record(slice_run).semantic_attempts) == (1, 0)


def test_a_question_that_lists_its_options_in_its_text_is_a_decision(slice_run: Slice) -> None:
    listed = AskedQuestion(
        kind=QuestionKind.CONFLICT,
        text="The check wants reach and the brief wants none. (a) Follow the check (b) Follow it",
    )
    step = Step(status=ResultStatus.BLOCKED, summary="they disagree", questions=(listed,))
    run = slice_run.carry(altered(api=(step, *GOOD.tasks["api"])))
    assert run.state is RunState.NEEDS_INPUT
    (question,) = slice_run.questions
    assert question.choices == ("(a) Follow the check", "(b) Follow it", STOP)


def test_a_blocked_result_with_a_flagged_decision_and_no_question_is_a_failed_attempt(
    slice_run: Slice,
) -> None:
    step = Step(
        status=ResultStatus.BLOCKED, summary="Need a wider scope", proposed_decisions=(SCOPE,)
    )
    run = slice_run.carry(altered(api=(step, *GOOD.tasks["api"])))
    assert run.state is RunState.PUBLISHING
    assert slice_run.questions == ()
    assert api_record(slice_run).semantic_attempts == 1


def test_a_candidate_with_a_flagged_decision_is_verified_and_the_flag_reaches_the_pull_request(
    slice_run: Slice,
) -> None:
    step = write(
        "src/api.txt", "reach and more\n", summary="describe reach", proposed_decisions=(SCOPE,)
    )
    run = slice_run.carry(altered(api=(step,)))
    assert run.state is RunState.PUBLISHING
    assert slice_run.questions == ()
    task = api_record(slice_run)
    assert (task.state, task.attempts, task.semantic_attempts) == (TaskState.ACCEPTED, 1, 0)
    (attempt,) = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert attempt.state is AttemptState.ACCEPTED
    assert attempt.result is not None
    assert attempt.result.flagged == (SCOPE,)
    data = report.build(
        slice_run.backend.records,
        slice_run.backend.inputs,
        slice_run.backend.evidence,
        slice_run.run_id,
    )
    manifest = slice_run.backend.inputs.manifest(run.input_revision)
    only_api = manifest.model_copy(update={"tasks": (manifest.task("api"),)})
    text = body(data, only_api, "")
    assert (
        "On task api, the worker flagged a decision: Also rewrite the notes format. "
        "Its reason: The reach lines read better as a table.\n"
    ) in text


def test_a_candidate_with_a_flagged_decision_that_fails_its_checks_is_a_rejected_attempt(
    slice_run: Slice,
) -> None:
    step = write("src/api.txt", "nothing useful\n", proposed_decisions=(SCOPE,))
    run = slice_run.carry(altered(api=(step, *GOOD.tasks["api"])))
    assert run.state is RunState.PUBLISHING
    assert slice_run.questions == ()
    first, _ = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert first.state is AttemptState.REJECTED
    assert [c.outcome.value for c in first.checks] == ["failed"]
    assert api_record(slice_run).semantic_attempts == 1


class OutOfFunds(ScriptedWorker):
    spends: tuple[str, ...] = ("api",)

    def work(self, assignment: Assignment) -> TaskResult:
        if assignment.task.id not in self.spends:
            return super().work(assignment)
        return TaskResult(
            status=ResultStatus.FAILED,
            summary="the model budget ran out: task:run/api has a limit of 1 USD",
            candidate_commit=None,
            artifacts=(),
            checks_claimed=(),
            uncertainties=(),
            proposed_decisions=(),
            next_context="",
            budget_spent=True,
        )


def test_a_spent_budget_fails_the_task_and_names_the_budget(slice_run: Slice) -> None:
    run = carry(
        slice_run.backend.records,
        slice_run.backend.inputs,
        slice_run.backend.scratch,
        slice_run.run_id,
        lambda workspace: OutOfFunds(GOOD, workspace.commit_all),
        slice_run.clock,
        evidence=slice_run.backend.evidence,
    )
    assert run.state is RunState.INCOMPLETE
    assert slice_run.questions == ()
    task = api_record(slice_run)
    assert (task.state, task.attempts, task.semantic_attempts) == (TaskState.FAILED, 1, 1)
    assert "the model budget is spent" in task.blocker
    assert "the model budget ran out: task:run/api" in task.blocker
    assert "(1 attempt ran)" in task.blocker


def test_three_counted_attempts_and_one_ask_fail_the_task_naming_four_attempts(
    backend: Backend, repo: Repo
) -> None:
    run = Slice(backend, repo, Ticking(), limit=3)
    script = altered(api=(ASK, GIVE_UP, GIVE_UP, GIVE_UP))
    assert run.carry(script).state is RunState.NEEDS_INPUT
    run.answer("The brief")
    assert run.carry(script).state is RunState.INCOMPLETE
    task = api_record(run)
    assert task.state is TaskState.FAILED
    assert task.blocker.startswith("attempt 3 of 3 allowed was turned down")
    assert "(4 attempts ran, 1 asked the owner)" in task.blocker


def test_a_third_ask_fails_the_task(slice_run: Slice) -> None:
    script = altered(api=(ASK,) * (MAX_ASKS + 1))
    for _ in range(MAX_ASKS):
        assert slice_run.carry(script).state is RunState.NEEDS_INPUT
        slice_run.answer("Keep asking", len(slice_run.questions) - 1)
    assert slice_run.carry(script).state is RunState.INCOMPLETE
    task = api_record(slice_run)
    assert task.state is TaskState.FAILED
    assert f"the worker asked {MAX_ASKS} times" in task.blocker
    assert f"({MAX_ASKS + 1} attempts ran, {MAX_ASKS + 1} asked the owner)" in task.blocker
    assert len(slice_run.questions) == MAX_ASKS


@pytest.mark.parametrize("stopped_at", [AttemptState.SUBMITTED, AttemptState.REJECTED])
def test_a_stored_result_of_the_old_shape_replays_as_an_ask(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch, stopped_at: AttemptState
) -> None:
    script = altered(api=(GIVE_UP, *GOOD.tasks["api"]))
    real = Session._move

    def interrupt(self: Session, record: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
        moved = real(self, record, target, *args, **kwargs)
        if target is stopped_at:
            raise KeyboardInterrupt
        return moved

    with monkeypatch.context() as old:
        old.setattr("relay_controller.local.classified", lambda result: result)
        old.setattr(Session, "_move", interrupt)
        with pytest.raises(KeyboardInterrupt):
            slice_run.carry(script)
    (stored,) = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert stored.result is not None
    assert (stored.result.status, stored.result.questions) == (ResultStatus.BLOCKED, (STUCK,))
    assert stored.result.asks
    run = slice_run.carry(script)
    assert run.state is RunState.NEEDS_INPUT
    (question,) = slice_run.questions
    assert (question.kind, question.asked_by, question.choices) == (
        QuestionKind.STUCK,
        Asker.WORKER,
        (STOP,),
    )
    assert question.text == STUCK.text
    assert (api_record(slice_run).attempts, api_record(slice_run).semantic_attempts) == (1, 0)
    assert api_record(slice_run).state is TaskState.BLOCKED


def stopped_after(
    monkeypatch: pytest.MonkeyPatch, target: AttemptState, *, old: bool = False
) -> Any:
    """Patch the session to stop right after the attempt moves to `target`, and, for `old`,
    to store results as they were stored before they were classified."""
    real = Session._move

    def interrupt(self: Session, record: Any, moved: Any, *args: Any, **kwargs: Any) -> Any:
        out = real(self, record, moved, *args, **kwargs)
        if moved is target:
            raise KeyboardInterrupt
        return out

    context = monkeypatch.context()
    patched = context.__enter__()
    if old:
        patched.setattr("relay_controller.local.classified", lambda result: result)
    patched.setattr(Session, "_move", interrupt)
    return context


def settled(run: Slice) -> tuple[Any, ...]:
    task = api_record(run)
    attempts = run.backend.records.attempts(run.run_id, "api")
    return (
        task.state,
        task.attempts,
        task.semantic_attempts,
        task.infrastructure_retries,
        [a.state for a in attempts],
        [a.failure_category for a in attempts],
        len(run.questions),
    )


class Spending(OutOfFunds):
    def work(self, assignment: Assignment) -> TaskResult:
        if assignment.number > 1:
            return ScriptedWorker.work(self, assignment)
        return super().work(assignment)


def carry_spending(run: Slice) -> Any:
    return carry(
        run.backend.records,
        run.backend.inputs,
        run.backend.scratch,
        run.run_id,
        lambda workspace: Spending(GOOD, workspace.commit_all),
        run.clock,
        evidence=run.backend.evidence,
    )


@pytest.mark.parametrize("stopped", [AttemptState.SUBMITTED, AttemptState.REJECTED])
@pytest.mark.parametrize("kind", ["gave up", "budget spent"])
def test_a_new_shape_result_replays_to_the_outcome_an_uninterrupted_run_reaches(
    tmp_path: Path, repo: Repo, monkeypatch: pytest.MonkeyPatch, kind: str, stopped: AttemptState
) -> None:
    def build(name: str) -> Slice:
        return Slice(file_backend(tmp_path / name), init_repo(tmp_path / f"{name}-repo"), Ticking())

    script = altered(api=(GIVE_UP, *GOOD.tasks["api"]))

    def go(run: Slice) -> None:
        if kind == "gave up":
            run.carry(script)
        else:
            carry_spending(run)

    whole, cut = build("whole"), build("cut")
    go(whole)
    context = stopped_after(monkeypatch, stopped)
    with pytest.raises(KeyboardInterrupt):
        go(cut)
    context.__exit__(None, None, None)
    go(cut)
    assert settled(cut) == settled(whole)
    assert api_record(cut).semantic_attempts == 1
    if kind == "budget spent":
        assert api_record(cut).state is TaskState.FAILED
        assert "the model budget is spent" in api_record(cut).blocker
    else:
        assert api_record(cut).infrastructure_retries == 0


@pytest.mark.parametrize("stopped", [AttemptState.SUBMITTED, AttemptState.REJECTED])
def test_a_stored_flag_only_result_of_the_old_shape_replays_as_an_approval_question(
    slice_run: Slice, monkeypatch: pytest.MonkeyPatch, stopped: AttemptState
) -> None:
    step = Step(
        status=ResultStatus.BLOCKED, summary="Need a wider scope", proposed_decisions=(SCOPE,)
    )
    script = altered(api=(step, *GOOD.tasks["api"]))
    context = stopped_after(monkeypatch, stopped, old=True)
    with pytest.raises(KeyboardInterrupt):
        slice_run.carry(script)
    context.__exit__(None, None, None)
    run = slice_run.carry(script)
    assert run.state is RunState.NEEDS_INPUT
    (question,) = slice_run.questions
    assert (question.kind, question.asked_by) == (QuestionKind.SCOPE, Asker.CONTROLLER)
    assert question.choices == ("Approve", "Decline", STOP)
    assert "Also rewrite the notes format" in question.text
    assert (api_record(slice_run).attempts, api_record(slice_run).semantic_attempts) == (1, 0)


def test_a_result_records_what_the_worker_reported_and_every_question_not_sent(
    slice_run: Slice,
) -> None:
    mixed = Step(
        status=ResultStatus.BLOCKED,
        summary="two doubts",
        questions=(ASKED, STUCK),
    )
    slice_run.carry(altered(api=(mixed, *GOOD.tasks["api"])))
    (question,) = slice_run.questions
    assert question.text == ASKED.text
    (attempt,) = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert attempt.result is not None
    assert attempt.result.unsent == (STUCK.text,)
    assert attempt.result.reported_status is None


def test_a_gave_up_result_records_its_reported_status_and_unsent_questions(
    slice_run: Slice,
) -> None:
    slice_run.carry(altered(api=(GIVE_UP, *GOOD.tasks["api"])))
    first, _ = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert first.result is not None
    assert first.result.status is ResultStatus.FAILED
    assert first.result.reported_status is ResultStatus.BLOCKED
    assert first.result.unsent == (STUCK.text,)


def test_a_failed_result_never_asks_whatever_questions_it_carries(slice_run: Slice) -> None:
    step = Step(status=ResultStatus.FAILED, summary="could not decide", questions=(ASKED,))
    run = slice_run.carry(altered(api=(step, *GOOD.tasks["api"])))
    assert run.state is RunState.PUBLISHING
    assert slice_run.questions == ()
    assert api_record(slice_run).semantic_attempts == 1
    first, _ = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert first.result is not None
    assert first.result.unsent == (ASKED.text,)
    assert ASKED.text in first.detail


def test_a_candidate_with_only_invalid_questions_is_verified_and_records_them(
    slice_run: Slice,
) -> None:
    step = write("src/api.txt", "reach and more\n", questions=(STUCK,))
    run = slice_run.carry(altered(api=(step,)))
    assert run.state is RunState.PUBLISHING
    assert slice_run.questions == ()
    (attempt,) = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert attempt.state is AttemptState.ACCEPTED
    assert attempt.result is not None
    assert attempt.result.unsent == (STUCK.text,)


def test_a_candidate_with_a_valid_question_asks_unverified_and_shows_its_flags(
    slice_run: Slice,
) -> None:
    step = write("src/api.txt", "reach and more\n", questions=(ASKED,), proposed_decisions=(SCOPE,))
    run = slice_run.carry(altered(api=(step, *GOOD.tasks["api"])))
    assert run.state is RunState.NEEDS_INPUT
    (question,) = slice_run.questions
    assert question.text.startswith(ASKED.text)
    assert "The worker also flags:" in question.text
    assert (
        "- Also rewrite the notes format (The reach lines read better as a table)" in question.text
    )
    (attempt,) = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert attempt.state is AttemptState.REJECTED
    assert attempt.checks == ()


class RunSpent(OutOfFunds):
    spends = ("api", "cli", "guide")


def test_a_spent_run_budget_fails_every_task_that_tries_and_cancels_its_dependants(
    slice_run: Slice,
) -> None:
    run = carry(
        slice_run.backend.records,
        slice_run.backend.inputs,
        slice_run.backend.scratch,
        slice_run.run_id,
        lambda workspace: RunSpent(GOOD, workspace.commit_all),
        slice_run.clock,
        evidence=slice_run.backend.evidence,
    )
    assert run.state is RunState.FAILED
    assert slice_run.questions == ()
    assert slice_run.states() == {
        "api": TaskState.FAILED,
        "cli": TaskState.FAILED,
        "guide": TaskState.CANCELLED,
    }
