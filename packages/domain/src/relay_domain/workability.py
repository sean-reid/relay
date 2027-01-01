"""Whether a run with questions can be worked: what its blocked tasks wait on."""

from collections.abc import Iterable
from dataclasses import dataclass

from relay_domain.questions import Question, about_run, drops
from relay_domain.runs import RunRecord
from relay_domain.states import CARRIED, RunState, TaskState
from relay_domain.tasks import TaskRecord


@dataclass(frozen=True)
class Workability:
    """Whether the controller can do anything with a run now.

    `waiting` holds the pending questions of its blocked tasks, `resumable` the blocked tasks
    whose questions are all answered, and `damaged` the (task, question id) of stored
    questions of blocked tasks that do not load. A blocked task with one is never resumable.
    """

    workable: bool
    waiting: tuple[Question, ...] = ()
    resumable: tuple[str, ...] = ()
    damaged: tuple[tuple[str, str], ...] = ()


def task_of(question_id: str) -> str:
    return question_id.rsplit("-", 2)[0]


def resumable_in(
    tasks: Iterable[TaskRecord], questions: Iterable[Question], damaged_ids: Iterable[str]
) -> tuple[tuple[Question, ...], tuple[str, ...], tuple[tuple[str, str], ...]]:
    """The pending questions of the blocked tasks, the blocked tasks with every question
    answered or one answered with a stop, and the damaged questions of blocked tasks.

    A task with a question answered with a stop is resumable at once, and its other questions
    wait on no one."""
    task_list = tuple(tasks)
    blocked = {task.task_id for task in task_list if task.state is TaskState.BLOCKED}
    asked = [q for q in questions if q.task_id in blocked and not about_run(q)]
    stopped = {q.task_id for q in asked if drops(q)}
    damaged = tuple(
        (task_of(question_id), question_id)
        for question_id in damaged_ids
        if task_of(question_id) in blocked and task_of(question_id) not in stopped
    )
    waiting = tuple(q for q in asked if q.pending and q.task_id not in stopped)
    stalled = {question.task_id for question in waiting} | {task for task, _ in damaged}
    return waiting, tuple(sorted(({q.task_id for q in asked} - stalled) | stopped)), damaged


def workability_of(
    run: RunRecord,
    tasks: Iterable[TaskRecord],
    questions: Iterable[Question],
    damaged_ids: Iterable[str],
    cut_question: str | None = None,
) -> Workability:
    """`cut_question` is the question the run's candidate waits on, if it waits on one."""
    if run.state in CARRIED:
        return Workability(True)
    if run.state is not RunState.NEEDS_INPUT:
        return Workability(False)
    task_list = tuple(tasks)
    if cut_question is not None:
        return _asked_about_run(cut_question, questions, damaged_ids)
    waiting, resumable, damaged = resumable_in(task_list, questions, damaged_ids)
    held = any(task.state is TaskState.READY for task in task_list)
    return Workability(bool(resumable) or held, waiting, resumable, damaged)


def _asked_about_run(
    cut_question: str, questions: Iterable[Question], damaged_ids: Iterable[str]
) -> Workability:
    """A run waiting on a question about itself can be worked once that one question no
    longer waits. A carry asks it again if it was never stored."""
    if cut_question in damaged_ids:
        return Workability(False, damaged=((task_of(cut_question), cut_question),))
    waiting = tuple(q for q in questions if q.question_id == cut_question and q.pending)
    return Workability(not waiting, waiting)


def unasked_blocked(
    tasks: Iterable[TaskRecord], questions: Iterable[Question], damaged_ids: Iterable[str]
) -> bool:
    """Whether a blocked task has neither a question nor a damaged one, which only a running
    loop's healing writes."""
    asked = {q.task_id for q in questions if not about_run(q)} | {task_of(i) for i in damaged_ids}
    return any(t.state is TaskState.BLOCKED and t.task_id not in asked for t in tasks)
