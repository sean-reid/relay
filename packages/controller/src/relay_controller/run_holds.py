"""Counting the short-disk holds of the steps that belong to the run and not to one task, and the
question about the run that too many in a row end in."""

from collections.abc import Callable
from dataclasses import dataclass

from relay_controller.closing import cancel_tasks, close_questions
from relay_controller.control import CANCEL_BLOCKER, CANCEL_CLOSED, CLOSER, CONTROLLER
from relay_controller.crashes import (
    DiskFullError,
    host_disk_full,
    too_often_full,
    too_often_short,
    unattributed,
)
from relay_controller.questions import controller_question
from relay_controller.sentences import (
    CUT_TAIL,
    HOLD_TAIL,
    combined_held,
    install_held,
    warm_held,
)
from relay_controller.session import Session
from relay_domain.outbox import ABOUT_RUN_SUFFIX
from relay_domain.questions import CANCEL_RUN, TRY_AGAIN, Question, QuestionKind, cancels
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.tasks import CandidateRecord
from relay_store.errors import DamagedQuestionError


@dataclass(frozen=True)
class HeldStep:
    """A step of the run: the candidate's two counts of its holds in a row, and its question."""

    full: str
    short: str
    body: Callable[[str], str]
    tail: str = HOLD_TAIL

    def why(self, candidate: CandidateRecord) -> str:
        """Why the step waits for the owner, or nothing while it may go on."""
        return too_often_full(getattr(candidate, self.full)) or too_often_short(
            getattr(candidate, self.short)
        )


COMBINED = HeldStep("disk_holds", "short_holds", combined_held, CUT_TAIL)
WARM = HeldStep("warm_disk_holds", "warm_short_holds", warm_held)
INSTALL = HeldStep("install_disk_holds", "install_short_holds", install_held)
STEPS = (COMBINED, WARM, INSTALL)
NO_HOLDS = {name: 0 for step in STEPS for name in (step.full, step.short)}


class RunHolds(Session):
    def _held_by_disk(self, step: HeldStep, error: Exception) -> RunRecord | None:
        """Count one more hold of `step` when `error` is a short disk; the run once that asks the
        owner, else None."""
        if not (isinstance(error, DiskFullError) or host_disk_full(error, self.directory)):
            return None
        self._prepare()
        candidate = self._candidate()
        name = step.short if unattributed(error) else step.full
        counted = candidate.model_copy(update={name: getattr(candidate, name) + 1})
        question = self._step_question(counted)
        if question is None:
            self.records.save_candidate(counted)
            return None
        self.records.save_candidate(
            counted.model_copy(update={"cut_question": question.question_id})
        )
        return self._ask_about_cuts(question)

    def _clear_holds(self, step: HeldStep) -> None:
        """End the row of holds of a step that ran through."""
        candidate = self.records.candidate(self.run_id)
        if candidate is not None and (
            getattr(candidate, step.full) or getattr(candidate, step.short)
        ):
            self.records.save_candidate(candidate.model_copy(update={step.full: 0, step.short: 0}))

    def _held_for_cuts(self) -> RunRecord | None:
        """The run when a question about it holds it or ended it, else None, with the counts
        cleared once the owner said to try again."""
        candidate = self.records.candidate(self.run_id)
        if candidate is None or candidate.cut_question is None:
            return None
        try:
            question = self.records.question(self.run_id, candidate.cut_question)
        except DamagedQuestionError:
            return self._wait_on_cuts(candidate)
        if question is None:
            return self._ask_about_cuts(self._unasked(candidate))
        if question.pending:
            return self._wait_on_cuts(candidate)
        if cancels(question):
            cancel_tasks(self.records, self.run_id, CANCEL_BLOCKER, CONTROLLER, self.clock)
            close_questions(
                self.records, self.run_id, CANCEL_BLOCKER, CANCEL_CLOSED, CLOSER, self.clock
            )
            return self._move_run(RunState.CANCELLED, "the owner cancelled the run")
        cleared = candidate.model_copy(update={**NO_HOLDS, "base_cuts": 0, "cut_question": None})
        self.records.save_candidate(cleared)
        return None

    def _unasked(self, candidate: CandidateRecord) -> Question:
        """The question the candidate names and the store does not have."""
        question = self._step_question(candidate)
        assert question is not None, "the candidate waits on a question nothing calls for"
        return question

    def _step_question(self, candidate: CandidateRecord) -> Question | None:
        """The question about the step held too often in a row, or None."""
        for step in STEPS:
            if why := step.why(candidate):
                return self._run_question(self.manifest.tasks[0].id, step.body(why), step.tail)
        return None

    def _ask_about_cuts(self, question: Question) -> RunRecord:
        self.records.ask([question])
        self.tally.asked()
        return self._wait_on_cuts(self._candidate())

    def _wait_on_cuts(self, candidate: CandidateRecord) -> RunRecord:
        found = (step.why(candidate) for step in STEPS)
        why = next(filter(None, found), "the combined check keeps being cut short")
        return self._move_run(RunState.NEEDS_INPUT, why)

    def _run_question(self, task_id: str, body: str, tail: str) -> Question:
        """A question about the whole run, filed under `task_id`, to try again or cancel."""
        number = self._tasks()[task_id].attempts
        prefix = f"{task_id}-{number}-"
        taken = [q.question_id for q in self.records.questions(self.run_id)]
        taken += self.records.damaged_questions(self.run_id)
        position = 1 + sum(each.startswith(prefix) for each in taken)
        question = controller_question(
            task_id,
            number,
            self.run_id,
            (),
            body,
            QuestionKind.OTHER,
            (TRY_AGAIN, CANCEL_RUN),
            self.clock(),
            f"{prefix}{position}{ABOUT_RUN_SUFFIX}",
            tail=tail,
        )
        return question.model_copy(update={"question_id": f"{prefix}{position}"})
