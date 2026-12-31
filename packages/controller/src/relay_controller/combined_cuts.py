"""The bounds on a combined check that keeps being cut short or stopped for a short disk, and
the question they end in."""

from relay_controller.crashes import too_often_short
from relay_controller.questions import controller_question
from relay_controller.session import Session
from relay_controller.verify import Verdict, all_passed, describe
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.outbox import ABOUT_RUN_SUFFIX
from relay_domain.questions import (
    CANCEL_RUN,
    TRY_AGAIN,
    Question,
    QuestionKind,
    cancels,
)
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.tasks import CandidateRecord, CheckRecord
from relay_store.errors import DamagedQuestionError

CUT_TAIL = (
    f'Choose "{CANCEL_RUN}" exactly to cancel the run; any other answer runs the combined '
    "check again."
)


def _cut(checks: tuple[CheckRecord, ...]) -> list[CheckRecord]:
    """The snapshot checks a timeout or a kill left without a verdict."""
    return [
        check
        for check in checks
        if check.adapter is CheckAdapter.SNAPSHOT and check.outcome is CheckOutcome.INCONCLUSIVE
    ]


class CombinedCuts(Session):
    def _counted_cuts(
        self, candidate: CandidateRecord, checks: tuple[CheckRecord, ...]
    ) -> tuple[CandidateRecord, Question | None]:
        """The candidate with its checks, and the question it owes the owner when an enduring
        run's combined check was cut short more than `max_infrastructure_retries` times in a
        row. Only a verdict ends a row."""
        judged = all_passed(checks) or Verdict(checks=checks).refuted
        cut = self.enduring and not judged and bool(_cut(checks))
        cuts = 0 if judged else candidate.base_cuts + cut
        short = 0 if judged else candidate.short_holds
        counted = candidate.model_copy(
            update={"checks": checks, "base_cuts": cuts, "short_holds": short}
        )
        if not cut or cuts <= self.manifest.execution.max_infrastructure_retries:
            return counted, None
        question = self._cut_question(counted)
        return counted.model_copy(update={"cut_question": question.question_id}), question

    def _held_for_cuts(self) -> RunRecord | None:
        """The run when a question about cut checks holds it or ended it, else None, with the
        count cleared once the owner said to try again."""
        candidate = self._candidate()
        if candidate.cut_question is None:
            return None
        try:
            question = self.records.question(self.run_id, candidate.cut_question)
        except DamagedQuestionError:
            return self._wait_on_cuts(candidate)
        if question is None:
            asked = self._short_question(candidate) or self._cut_question(candidate)
            return self._ask_about_cuts(asked)
        if question.pending:
            return self._wait_on_cuts(candidate)
        if cancels(question):
            return self._move_run(RunState.CANCELLED, "the owner cancelled the run")
        cleared = candidate.model_copy(
            update={"base_cuts": 0, "short_holds": 0, "cut_question": None}
        )
        self.records.save_candidate(cleared)
        return None

    def _held_short(self, candidate: CandidateRecord) -> RunRecord | None:
        """Count one more combined check stopped for a short disk nothing accounts for; the run
        once that asks the owner, else None."""
        counted = candidate.model_copy(update={"short_holds": candidate.short_holds + 1})
        question = self._short_question(counted)
        if question is None:
            self.records.save_candidate(counted)
            return None
        self.records.save_candidate(
            counted.model_copy(update={"cut_question": question.question_id})
        )
        return self._ask_about_cuts(question)

    def _ask_about_cuts(self, question: Question) -> RunRecord:
        self.records.ask([question])
        self.tally.asked()
        return self._wait_on_cuts(self._candidate())

    def _wait_on_cuts(self, candidate: CandidateRecord) -> RunRecord:
        why = too_often_short(candidate.short_holds) or "the combined check keeps being cut short"
        return self._move_run(RunState.NEEDS_INPUT, why)

    def _short_question(self, candidate: CandidateRecord) -> Question | None:
        """The question about a combined check too often stopped for a short disk, or None."""
        if not (why := too_often_short(candidate.short_holds)):
            return None
        body = f"The combined check could not finish, so the run is blocked: {why}."
        return self._run_question(self.manifest.tasks[0].id, body)

    def _cut_question(self, candidate: CandidateRecord) -> Question:
        """The question about the candidate's cut checks, filed under the task that owns the
        first of them."""
        cut = _cut(candidate.checks)
        definitions = self._checks(check.check_id for check in cut)
        task_id = next(
            task.id for task in self.manifest.tasks if cut[0].check_id in task.acceptance_checks
        )
        limits = ", ".join(f"{each.id} {each.timeout_seconds} s" for each in definitions)
        count = candidate.base_cuts
        times = "once" if count == 1 else f"{count} times in a row"
        body = (
            f"The combined check was cut short {times}, so the run "
            f"is blocked: {describe(cut)}\nTime limit of each run of the check: {limits}."
        )
        return self._run_question(task_id, body)

    def _run_question(self, task_id: str, body: str) -> Question:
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
            tail=CUT_TAIL,
        )
        return question.model_copy(update={"question_id": f"{prefix}{position}"})
