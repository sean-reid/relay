"""What a run's blocker says while its questions wait."""

from datetime import timedelta

from records_fixture import T0
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind, raised
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import TaskRecord
from relay_store.summary import blocker


def task(name: str, state: TaskState, reason: str = "") -> TaskRecord:
    return TaskRecord(
        schema_version="1.0",
        run_id="0194f5a0-0000-7000-8000-000000000001",
        task_id=name,
        input_revision="a" * 64,
        state=state,
        version=1,
        blocker=reason,
        updated_at=T0 + timedelta(minutes=1),
    )


def asked(name: str, position: int = 1, answered: bool = False) -> Question:
    held = raised(
        AskedQuestion(kind=QuestionKind.OTHER, text="Which one?"),
        run_id="0194f5a0-0000-7000-8000-000000000001",
        task_id=name,
        attempt_id=f"{name}-1",
        number=1,
        position=position,
        asked_by=Asker.WORKER,
        at=T0,
    )
    if not answered:
        return held
    return Question.model_validate(
        {
            **held.model_dump(),
            "state": "answered",
            "answer": "This one",
            "answered_by": Actor(kind=ActorKind.OWNER, id="owner"),
            "answered_at": T0,
            "version": 1,
        }
    )


def test_pending_questions_are_counted_and_their_tasks_named_ahead_of_the_blocked_tasks() -> None:
    tasks = [task("api", TaskState.BLOCKED, "needs the owner"), task("cli", TaskState.BLOCKED)]
    waiting = [asked("api"), asked("api", 2), asked("cli")]
    assert blocker(RunState.NEEDS_INPUT, tasks, lambda: None, waiting) == (
        "3 questions wait for your answer, on api, cli."
    )
    assert blocker(RunState.NEEDS_INPUT, tasks, lambda: None, waiting[:1]) == (
        "1 question waits for your answer, on api."
    )


def test_more_than_three_tasks_with_questions_are_summed_up() -> None:
    waiting = [asked(name) for name in ("a", "b", "c", "d", "e")]
    assert blocker(RunState.RUNNING, [], lambda: None, waiting) == (
        "5 questions wait for your answer, on a, b, c and 2 more."
    )


def test_answered_questions_say_nothing_of_their_own() -> None:
    tasks = [task("api", TaskState.BLOCKED, "needs the owner")]
    said = blocker(RunState.NEEDS_INPUT, tasks, lambda: None, [asked("api", answered=True)])
    assert said == "blocked: api, latest reason: needs the owner"


def test_a_run_stopped_with_a_reason_says_the_reason_even_when_a_task_failed() -> None:
    tasks = [
        task("api", TaskState.FAILED, "attempt 2 of 2 allowed was turned down"),
        task("cli", TaskState.CANCELLED, "the run passed its deadline"),
    ]
    said = blocker(
        RunState.INCOMPLETE, tasks, lambda: "the run passed its deadline; failed tasks: api"
    )
    assert said == "the run passed its deadline; failed tasks: api"
    cancelled_by_a_failure = [tasks[0], task("cli", TaskState.CANCELLED)]
    assert blocker(RunState.INCOMPLETE, cancelled_by_a_failure, lambda: "failed tasks: api") == (
        "failed: api, latest reason: attempt 2 of 2 allowed was turned down"
    )
