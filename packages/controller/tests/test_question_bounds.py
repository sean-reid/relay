"""What an assignment carries is bounded, and each cut says how much it took."""

from datetime import UTC, datetime

from relay_controller import feedback
from relay_controller.questions import STOP_NOTE, blocked_question, stuck_question
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState, FailureCategory, TaskState
from relay_domain.tasks import AttemptRecord, CheckRecord, TaskRecord

RUN = "0194f5a0-0000-7000-8000-000000000001"
AT = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)


def check(check_id: str, *lines: str) -> CheckRecord:
    return CheckRecord(
        check_id=check_id,
        version=1,
        adapter=CheckAdapter.COMMAND,
        outcome=CheckOutcome.FAILED,
        commit="a" * 40,
        detail="\n".join(lines),
    )


def attempt(
    number: int,
    checks: tuple[CheckRecord, ...] = (),
    note: str = "",
    uncertainties: tuple[str, ...] = (),
) -> AttemptRecord:
    result = TaskResult(
        status=ResultStatus.CANDIDATE,
        summary="done",
        candidate_commit="b" * 40,
        artifacts=(),
        checks_claimed=(),
        uncertainties=uncertainties,
        proposed_decisions=(),
        next_context=note,
    )
    return AttemptRecord(
        schema_version="1.0",
        run_id=RUN,
        task_id="api",
        attempt_id=f"api-{number}",
        number=number,
        input_revision="c" * 64,
        state=AttemptState.REJECTED,
        version=2,
        holder="local-worker",
        fencing_token=number,
        base_commit="d" * 40,
        result=result,
        checks=checks,
        failure_category=FailureCategory.SEMANTIC,
        detail="failed",
        updated_at=AT,
    )


def test_feedback_comes_from_the_last_three_rejected_attempts() -> None:
    attempts = [attempt(n, (check(f"check-{n}", "exited with status 1"),)) for n in range(1, 6)]
    kept = feedback.history(attempts)
    assert [(entry.attempt, entry.check_id) for entry in kept] == [
        (2, "earlier-attempts"),
        (3, "check-3"),
        (4, "check-4"),
        (5, "check-5"),
    ]
    assert feedback.FEEDBACK_ATTEMPTS == 3
    assert kept[0].lines == ("2 earlier attempts not shown",)
    assert feedback.history(attempts[2:]) == kept[1:]


def test_an_entry_keeps_20_lines_and_says_how_many_it_cut() -> None:
    lines = [f"case-{n}: expected 1" for n in range(25)]
    (entry,) = feedback.history([attempt(1, (check("held", *lines),))])
    assert entry.lines[:20] == tuple(lines[:20])
    assert entry.lines[20:] == ("[5 more lines cut]",)
    (whole,) = feedback.history([attempt(1, (check("held", *lines[:20]),))])
    assert len(whole.lines) == 20


def test_a_line_keeps_200_characters_and_says_how_many_it_cut() -> None:
    (entry,) = feedback.history([attempt(1, (check("held", "x" * 200, "y" * 450),))])
    assert entry.lines[0] == "x" * 200
    assert entry.lines[1] == "y" * 200 + " [250 more characters cut]"


def test_notes_are_the_last_two_and_each_keeps_2000_characters() -> None:
    attempts = [attempt(n, note=f"{n}" * 2500) for n in range(1, 4)]
    kept = feedback.notes(attempts)
    assert len(kept) == 2
    assert kept[0] == "2" * 2000 + " [500 more characters cut]"
    assert kept[1].startswith("3" * 2000)
    assert feedback.notes([attempt(1, note="short")]) == ("short",)


def answered(position: int, text: str, answer: str) -> object:
    asked = raised(
        AskedQuestion(kind=QuestionKind.OTHER, text=text),
        run_id=RUN,
        task_id="api",
        attempt_id="api-1",
        number=1,
        position=position,
        asked_by=Asker.WORKER,
        at=AT,
    )
    return asked.model_copy(
        update={
            "state": "answered",
            "answer": answer,
            "answered_by": Actor(kind=ActorKind.OWNER, id="owner"),
            "answered_at": AT,
            "version": 1,
        }
    )


def test_answers_are_the_last_ten_with_text_and_answer_clipped() -> None:
    held = [answered(n, f"question {n}?" + "q" * 1500, "a" * 2000) for n in range(1, 13)]
    kept = feedback.answers(held)  # type: ignore[arg-type]
    assert len(kept) == 11
    assert (kept[0].question, kept[0].answer) == ("2 earlier answers not shown", "")
    assert kept[1].question.startswith("question 3?")
    assert kept[1].question.endswith(f" [{len('question 3?') + 1500 - 1000} more characters cut]")
    assert kept[1].answer == "a" * 2000
    assert len(feedback.answers(held[2:])) == 10  # type: ignore[arg-type]
    long = feedback.answers([answered(1, "q", "z" * 2000)])  # type: ignore[list-item]
    assert long[0].answer == "z" * 2000


def task() -> TaskRecord:
    return TaskRecord(
        schema_version="1.0",
        run_id=RUN,
        task_id="api",
        input_revision="c" * 64,
        state=TaskState.RUNNING,
        version=1,
        updated_at=AT,
    )


def test_a_stuck_question_lists_each_failing_id_once_and_at_most_twenty() -> None:
    first = (check("alpha", *[f"id-{n}" for n in range(30)]), check("beta", "id-1", "id-2"))
    earlier, latest = attempt(2, first), attempt(3, first)
    question = stuck_question(task(), earlier, latest, [], AT).text
    assert "Failing checks:\n- alpha\n- beta" in question
    assert question.count("- id-1\n") == 1
    assert "- id-19\n" in question
    assert "- id-20" not in question
    assert "and 10 more" in question


def test_a_stuck_question_lists_at_most_five_uncertainties_of_300_characters() -> None:
    tell = tuple("u" * 400 + str(n) for n in range(7))
    both = (check("alpha", "exited with status 1"),)
    question = stuck_question(
        task(), attempt(2, both), attempt(3, both, uncertainties=tell), [], AT
    )
    shown = question.text.split("uncertainties:\n")[1].split("\nTry again")[0]
    assert shown.count("u" * 300 + " [101 more characters cut]") == 5
    assert "and 2 more" in shown


def test_a_stuck_question_keeps_the_stop_instruction_whole_however_long_the_rest_is() -> None:
    lines = [f"{n:03d}" + "x" * 197 for n in range(20)]
    both = (check("alpha", *lines),)
    tell = tuple("u" * 400 for _ in range(5))
    question = stuck_question(
        task(), attempt(2, both), attempt(3, both, uncertainties=tell), [], AT
    )
    assert len(question.text) <= 4000
    assert question.text.endswith(f"Try again, or stop the task?\n{STOP_NOTE}")
    assert question.choices == ("Try again", "Stop this task")


def test_a_blocked_question_keeps_the_stop_instruction_whole_for_a_long_detail() -> None:
    question = blocked_question(task(), "d" * 6000, [], AT)
    assert len(question.text) <= 4000
    assert question.text.endswith(f"\n{STOP_NOTE}")
    assert question.text.startswith("Task api is blocked: ddd")
    assert question.choices == ("Try again", "Stop this task")


def outcome(check_id: str, result: CheckOutcome, detail: str) -> CheckRecord:
    return check(check_id).model_copy(update={"outcome": result, "detail": detail})


def test_the_worker_is_told_of_failed_checks_and_not_of_checks_that_did_not_run_or_broke() -> None:
    mixed = attempt(
        1,
        (
            outcome("builds", CheckOutcome.FAILED, "error: bad tactic"),
            outcome("axioms", CheckOutcome.NOT_RUN, "the build did not pass"),
            outcome("kernel", CheckOutcome.ENVIRONMENT_ERROR, "the sandbox failed: docker died"),
            outcome("fine", CheckOutcome.PASSED, ""),
        ),
    )
    told = feedback.history([mixed])
    assert [(entry.check_id, entry.lines) for entry in told] == [("builds", ("error: bad tactic",))]


def test_an_attempt_the_infrastructure_failed_is_not_told_to_the_worker() -> None:
    broken = attempt(1, (outcome("builds", CheckOutcome.ENVIRONMENT_ERROR, "the sandbox failed"),))
    broken = broken.model_copy(update={"failure_category": FailureCategory.INFRASTRUCTURE})
    assert feedback.history([broken]) == ()
    assert feedback.failures(broken)


def test_an_attempt_whose_only_failures_were_not_the_workers_leaves_no_entry() -> None:
    quiet = attempt(1, (outcome("builds", CheckOutcome.NOT_RUN, "the build did not pass"),))
    assert feedback.history([quiet]) == ()


def test_the_real_failure_of_an_earlier_attempt_is_kept_beside_an_infrastructure_one() -> None:
    real = attempt(1, (check("builds", "error: bad tactic"),))
    flaky = attempt(2, (outcome("builds", CheckOutcome.ENVIRONMENT_ERROR, "no docker"),))
    flaky = flaky.model_copy(update={"failure_category": FailureCategory.INFRASTRUCTURE})
    assert [e.attempt for e in feedback.history([real, flaky])] == [1]
