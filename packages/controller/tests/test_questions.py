"""A run that asks its owner, waits, and goes on with the answer, on the file store and the cloud."""

from datetime import timedelta
from pathlib import Path

import pytest
from question_support import (
    ASK,
    ASKED,
    WRONG,
    Slice,
    Ticking,
    asking,
    two_api_checks,
    with_second_api_check,
)
from question_support import backend as backend
from question_support import slice_run as slice_run
from slice_support import GOOD, OWNER, Submit, altered, scripted, submit_slice_to, write

from records_fixture import damage
from relay_controller.local import carry
from relay_controller.main import main
from relay_controller.questions import workable
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.worker import Answered, Assignment, Feedback
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind
from relay_domain.results import ProposedDecision, ResultStatus, TaskResult
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.backend import Backend, file_backend
from relay_store.local import LocalStore
from relay_store.summary import summarise
from repo_fixture import Repo


def test_a_worker_that_asks_leaves_its_question_and_the_run_waits(slice_run: Slice) -> None:
    run = slice_run.carry(asking())
    assert run.state is RunState.NEEDS_INPUT
    assert slice_run.states() == {
        "api": TaskState.BLOCKED,
        "cli": TaskState.ACCEPTED,
        "guide": TaskState.PENDING,
    }
    (question,) = slice_run.questions
    assert (question.question_id, question.task_id, question.attempt_id) == (
        "api-1-1",
        "api",
        "api-1",
    )
    assert (question.kind, question.asked_by, question.pending) == (
        QuestionKind.CONFLICT,
        Asker.WORKER,
        True,
    )
    assert (question.text, question.choices) == (ASKED.text, ASKED.choices)
    (attempt,) = slice_run.backend.records.attempts(slice_run.run_id, "api")
    assert attempt.state is AttemptState.REJECTED
    (task,) = [t for t in slice_run.backend.records.tasks(slice_run.run_id) if t.task_id == "api"]
    assert (task.attempts, task.semantic_attempts) == (1, 0)


def test_a_task_that_does_not_depend_on_the_asking_one_is_finished_meanwhile(
    slice_run: Slice,
) -> None:
    slice_run.carry(asking())
    (cli,) = slice_run.backend.records.attempts(slice_run.run_id, "cli")
    assert cli.state is AttemptState.ACCEPTED
    assert [a.task.id for a in slice_run.seen] == ["api", "cli"]


def test_running_again_with_the_question_pending_changes_nothing(slice_run: Slice) -> None:
    first = slice_run.carry(asking())
    events = slice_run.backend.records.events(slice_run.run_id)
    assert not workable(slice_run.backend.records, slice_run.run_id)
    assert slice_run.carry(asking()) == first
    assert slice_run.backend.records.events(slice_run.run_id) == events
    assert [a.task.id for a in slice_run.seen] == ["api", "cli"]


def test_the_command_says_which_questions_are_waiting(
    store: LocalStore, submit_slice: Submit, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = submit_slice()
    script = Path(store.root).parent / "script.json"
    script.write_text(Script(tasks={**GOOD.tasks, "api": (ASK,)}).model_dump_json())
    assert main(["run", run_id, "--script", str(script), "--store", str(store.root)]) == 1
    assert main(["run", run_id, "--script", str(script), "--store", str(store.root)]) == 1
    printed = capsys.readouterr().out
    assert printed.count("run " + run_id + "  needs_input") == 2
    assert printed.count("waiting  api-1-1  task api") == 2
    assert ASKED.text not in printed

    damage(store, store.questions(run_id)[0])
    assert main(["run", run_id, "--script", str(script), "--store", str(store.root)]) == 1
    assert f"damaged  run {run_id}  task api  question api-1-1" in capsys.readouterr().out


def test_the_asking_attempt_does_not_use_up_a_semantic_attempt(
    backend: Backend, repo: Repo
) -> None:
    tight = Slice(backend, repo, Ticking(), limit=2)
    script = altered(api=(ASK, WRONG, *GOOD.tasks["api"]))
    tight.carry(script)
    tight.answer("The brief")
    run = tight.carry(script)
    assert run.state is RunState.PUBLISHING
    (task,) = [t for t in tight.backend.records.tasks(tight.run_id) if t.task_id == "api"]
    assert (task.attempts, task.semantic_attempts) == (3, 1)


def test_an_answered_run_resumes_with_the_answer_in_the_next_assignment(slice_run: Slice) -> None:
    slice_run.carry(asking())
    assert slice_run.states()["api"] is TaskState.BLOCKED
    slice_run.answer("The brief")
    assert workable(slice_run.backend.records, slice_run.run_id)
    run = slice_run.carry(asking())
    assert run.state is RunState.PUBLISHING
    second = [a for a in slice_run.seen if a.task.id == "api"][1]
    assert second.number == 2
    assert second.answers == (Answered(question=ASKED.text, answer="The brief"),)
    assert next(a for a in slice_run.seen if a.task.id == "api").answers == ()
    moves = slice_run.backend.records.events(slice_run.run_id)
    states = [e.new_state for e in moves if e.entity.value == "run"]
    assert states == [
        "queued",
        "running",
        "needs_input",
        "queued",
        "running",
        "verifying",
        "publishing",
    ]
    answered = slice_run.questions[0]
    assert (answered.answered_by, answered.answer, answered.pending) == (OWNER, "The brief", False)


def test_the_time_a_run_waited_moves_its_deadline(backend: Backend, repo: Repo) -> None:
    clock = Ticking()
    waiting = Slice(backend, repo, clock)
    run = waiting.carry(asking())
    assert run.state is RunState.NEEDS_INPUT
    clock.wait(timedelta(hours=5))
    waiting.answer("The brief")
    resumed = waiting.carry(asking())
    shift = resumed.deadline_at - run.deadline_at
    assert timedelta(hours=5) <= shift < timedelta(hours=5, minutes=1)
    assert resumed.deadline_at == waiting.backend.records.run(waiting.run_id).deadline_at


def test_a_second_unanswered_question_keeps_its_task_waiting(slice_run: Slice) -> None:
    two = Step(
        status=ResultStatus.BLOCKED,
        summary="two doubts",
        questions=(ASKED, AskedQuestion(kind=QuestionKind.SCOPE, text="May I touch the build?")),
    )
    script = altered(api=(two, *GOOD.tasks["api"]))
    slice_run.carry(script)
    assert [q.question_id for q in slice_run.questions] == ["api-1-1", "api-1-2"]
    slice_run.answer("The brief", 0)
    assert not workable(slice_run.backend.records, slice_run.run_id)
    assert slice_run.carry(script).state is RunState.NEEDS_INPUT
    slice_run.answer("No", 1)
    assert slice_run.carry(script).state is RunState.PUBLISHING


def stuck_script(*attempts: Step) -> Script:
    return altered(api=attempts)


def stuck(slice_run: Slice) -> Question:
    run = slice_run.carry(stuck_script(WRONG, WRONG, *GOOD.tasks["api"]))
    assert run.state is RunState.NEEDS_INPUT
    (question,) = slice_run.questions
    return question


def test_the_same_failure_twice_asks_the_owner_instead_of_trying_again(slice_run: Slice) -> None:
    question = stuck(slice_run)
    assert (question.kind, question.asked_by) == (QuestionKind.STUCK, Asker.CONTROLLER)
    assert question.choices == ("Try again", "Drop the task")
    assert "Failing checks:\n- api-has-reach" in question.text
    assert "Failing ids:\n- exited with status 1" in question.text
    assert question.attempt_id == "api-2"
    assert [a.number for a in slice_run.seen if a.task.id == "api"] == [1, 2]
    (task,) = [t for t in slice_run.backend.records.tasks(slice_run.run_id) if t.task_id == "api"]
    assert (task.state, task.semantic_attempts) == (TaskState.BLOCKED, 2)


def test_try_again_passes_the_answer_and_the_failures_to_the_next_attempt(
    slice_run: Slice,
) -> None:
    question = stuck(slice_run)
    slice_run.answer(question.choices[0])
    run = slice_run.carry(stuck_script(WRONG, WRONG, *GOOD.tasks["api"]))
    assert run.state is RunState.PUBLISHING
    third = [a for a in slice_run.seen if a.task.id == "api"][2]
    assert third.answers == (Answered(question=question.text, answer="Try again"),)
    assert third.feedback == (
        Feedback(attempt=1, check_id="api-has-reach", lines=("exited with status 1",)),
        Feedback(attempt=2, check_id="api-has-reach", lines=("exited with status 1",)),
    )
    assert third.notes == ("I tried the plain wording",) * 2


def test_drop_the_task_fails_it(slice_run: Slice) -> None:
    question = stuck(slice_run)
    slice_run.answer(question.choices[1])
    run = slice_run.carry(stuck_script(WRONG, WRONG, *GOOD.tasks["api"]))
    assert run.state is RunState.INCOMPLETE
    assert slice_run.states() == {
        "api": TaskState.FAILED,
        "cli": TaskState.ACCEPTED,
        "guide": TaskState.CANCELLED,
    }
    assert [a.number for a in slice_run.seen if a.task.id == "api"] == [1, 2]


def test_a_failing_set_that_changes_is_retried_without_asking(backend: Backend, repo: Repo) -> None:
    run_id = submit_slice_to(
        repo, backend.records, backend.inputs, two_api_checks, with_second_api_check
    )
    both = write("src/api.txt", "nothing\n")
    one = write("src/api.txt", "reach only\n")
    good = write("src/api.txt", "reach and more\n")
    run = carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        run_id,
        scripted(altered(api=(both, one, good))),
        Ticking(),
        evidence=backend.evidence,
    )
    assert run.state is RunState.PUBLISHING
    assert backend.records.questions(run_id) == ()


def test_a_blocked_result_without_questions_gets_one_from_its_summary(slice_run: Slice) -> None:
    bare = Step(status=ResultStatus.BLOCKED, summary="I need a decision about the notes format")
    run = slice_run.carry(altered(api=(bare, *GOOD.tasks["api"])))
    assert run.state is RunState.NEEDS_INPUT
    (question,) = slice_run.questions
    assert (question.kind, question.asked_by) == (QuestionKind.OTHER, Asker.CONTROLLER)
    assert question.text == "I need a decision about the notes format"


class Deciding(ScriptedWorker):
    def work(self, assignment: Assignment) -> TaskResult:
        if assignment.task.id != "api" or assignment.number > 1:
            return super().work(assignment)
        return TaskResult(
            status=ResultStatus.CANDIDATE,
            summary="done, but",
            candidate_commit=self._commit(assignment.tree, "api: reach"),
            artifacts=(),
            checks_claimed=(),
            uncertainties=(),
            proposed_decisions=(
                ProposedDecision(
                    summary="Raise the model budget by 2 USD",
                    rationale="The proof needs a longer search",
                    changes_scope=False,
                    changes_theorem_meaning=False,
                    changes_budget=True,
                ),
            ),
            next_context="",
        )


def test_a_decision_that_needs_the_owner_becomes_a_question(slice_run: Slice) -> None:
    run = carry(
        slice_run.backend.records,
        slice_run.backend.inputs,
        slice_run.backend.scratch,
        slice_run.run_id,
        lambda workspace: Deciding(GOOD, workspace.commit_all),
        slice_run.clock,
        evidence=slice_run.backend.evidence,
    )
    assert run.state is RunState.NEEDS_INPUT
    (question,) = slice_run.questions
    assert (question.kind, question.asked_by) == (QuestionKind.BUDGET, Asker.CONTROLLER)
    assert "Raise the model budget by 2 USD" in question.text
    assert "The proof needs a longer search" in question.text
    assert question.choices == ("Approve", "Decline")


def test_a_waiting_run_from_before_questions_existed_gets_one_to_answer(
    tmp_path: Path, repo: Repo
) -> None:
    store = file_backend(tmp_path / "store")
    old = Slice(store, repo, Ticking())
    old.carry(asking())
    for stored in (store.scratch.run_directory(old.run_id) / "questions").glob("*.json"):
        stored.unlink()
    assert not old.questions
    run = old.carry(asking())
    assert run.state is RunState.NEEDS_INPUT
    (question,) = old.questions
    assert (question.task_id, question.asked_by, question.kind) == (
        "api",
        Asker.CONTROLLER,
        QuestionKind.OTHER,
    )
    assert "the worker needs the owner" in question.text
    old.answer("Try again")
    assert old.carry(asking()).state is RunState.PUBLISHING


def test_the_summary_of_a_waiting_run_counts_its_questions_and_equals_a_rebuild(
    slice_run: Slice,
) -> None:
    slice_run.carry(asking())
    records = slice_run.backend.records
    saved = records.summaries([slice_run.run_id])[slice_run.run_id]
    assert saved.blocker == "1 question waits for your answer, on api."
    assert saved == summarise(records, slice_run.backend.evidence, slice_run.run_id)
    slice_run.answer("The brief")
    resumed = slice_run.carry(asking())
    assert resumed.state is RunState.PUBLISHING
    final = records.summaries([slice_run.run_id])[slice_run.run_id]
    assert final.blocker == "Ready to publish; it waits for you to open the pull request."
    assert final == summarise(records, slice_run.backend.evidence, slice_run.run_id)
