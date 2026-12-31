"""The bound on a combined check that keeps being cut short, and the question it ends in."""

from relay_controller.run_holds import COMBINED, RunHolds
from relay_controller.sentences import CUT_TAIL, checks_cut
from relay_controller.verify import Verdict, all_passed, describe
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.questions import Question
from relay_domain.tasks import CandidateRecord, CheckRecord


def _cut(checks: tuple[CheckRecord, ...]) -> list[CheckRecord]:
    """The snapshot checks a timeout or a kill left without a verdict."""
    return [
        check
        for check in checks
        if check.adapter is CheckAdapter.SNAPSHOT and check.outcome is CheckOutcome.INCONCLUSIVE
    ]


class CombinedCuts(RunHolds):
    def _counted_cuts(
        self, candidate: CandidateRecord, checks: tuple[CheckRecord, ...]
    ) -> tuple[CandidateRecord, Question | None]:
        """The candidate with its checks, and the question it owes the owner when an enduring
        run's combined check was cut short more than `max_infrastructure_retries` times in a
        row. Only a verdict ends a row."""
        judged = all_passed(checks) or Verdict(checks=checks).refuted
        cut = self.enduring and not judged and bool(_cut(checks))
        cuts = 0 if judged else candidate.base_cuts + cut
        held = dict.fromkeys((COMBINED.full, COMBINED.short), 0) if judged else {}
        counted = candidate.model_copy(update={"checks": checks, "base_cuts": cuts, **held})
        if not cut or cuts <= self.manifest.execution.max_infrastructure_retries:
            return counted, None
        question = self._cut_question(counted)
        return counted.model_copy(update={"cut_question": question.question_id}), question

    def _unasked(self, candidate: CandidateRecord) -> Question:
        return self._step_question(candidate) or self._cut_question(candidate)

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
        body = checks_cut(times, describe(cut), limits)
        return self._run_question(task_id, body, CUT_TAIL)
