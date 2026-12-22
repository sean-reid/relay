"""The review of a change task's diff by a model in a fresh context, which accepts the candidate
or turns it down before the attempt is accepted."""

from collections.abc import Sequence

from relay_controller.breaking import changed_text, patch_text
from relay_controller.closing import VERIFIER
from relay_controller.crashes import crash_detail
from relay_controller.environments import note_of
from relay_controller.lean_reuse import stamped
from relay_controller.questioning import Questioning
from relay_controller.questions import controller_question
from relay_controller.session import HOLDER
from relay_controller.verify import Verdict
from relay_controller.worker import Assignment, AttemptHeldError, Reviewer
from relay_domain.questions import ACCEPT_AS_IS, STOP, QuestionKind
from relay_domain.review import (
    ReviewRecord,
    ReviewVerdict,
    finding_text,
    rejection_detail,
)
from relay_domain.routes import model_of, review_policy
from relay_domain.states import AttemptState, FailureCategory, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord, attempt_route_policy
from relay_store.gitio import GitError

REVIEW_REJECTIONS = 3
NO_REVIEWER = "the worker cannot review a change, so its candidate was not accepted"
REVIEW_NOTE = (
    f'Choose "{ACCEPT_AS_IS}" to accept the last candidate, whose checks passed, or "{STOP}" '
    "to fail the task. Any other answer reviews the same candidate again."
)
OWNER_ACCEPTED = "the owner accepted the candidate as it is, though the review rejected it"
REVIEW_FAILED = "the review did not end with a verdict"


def rejections(attempts: Sequence[AttemptRecord]) -> int:
    """How many reviews of the task's candidates ended in a rejection."""
    return sum(
        1
        for attempt in attempts
        if attempt.review is not None
        and attempt.review.verdict is not None
        and not attempt.review.verdict.approved
    )


class Reviewing(Questioning):
    def _close_reviews(self, attempts: Sequence[AttemptRecord]) -> Sequence[AttemptRecord]:
        """End the review attempts an interrupted controller left open, and return the attempts
        as they now stand."""
        open_reviews = [
            attempt
            for attempt in attempts
            if attempt.review is not None
            and attempt.state in (AttemptState.CLAIMED, AttemptState.RUNNING)
        ]
        for attempt in open_reviews:
            detail = "the controller stopped while this review was open"
            self._move(
                attempt,
                AttemptState.CRASHED,
                detail,
                failure_category=FailureCategory.INFRASTRUCTURE,
                detail=detail,
            )
        if not open_reviews:
            return attempts
        return self.records.attempts(self.run_id, attempts[0].task_id)

    def _review_passed(
        self, record: TaskRecord, attempt: AttemptRecord, candidate: str, verdict: Verdict
    ) -> bool:
        """Whether the candidate may be accepted. A task that is not a change always may. For a
        change, a model reads the diff first: an approval accepts, a rejection turns the candidate
        down and its findings go to the next attempt, and a review that ends with no verdict is
        never an approval."""
        task = self._task(record.task_id)
        if not task.change:
            return True
        reviewer = self.worker
        if not isinstance(reviewer, Reviewer):
            self._reject(attempt, FailureCategory.INFRASTRUCTURE, NO_REVIEWER, verdict)
            self._block(record, NO_REVIEWER)
            return False
        started = self._start_review(task.id, attempt, candidate)
        assignment = self._review_assignment(started, attempt, candidate, verdict)
        try:
            found = reviewer.review(assignment)
            if not isinstance(found, ReviewVerdict):
                raise TypeError(f"the review answered with a {type(found).__name__}")
        except AttemptHeldError as error:
            self._end_review(started, AttemptState.CANCELLED, str(error))
            self._retry_review(record, attempt, str(error), verdict)
            return False
        except Exception as error:
            detail = f"{REVIEW_FAILED}: {crash_detail(error)}"
            self._end_review(started, AttemptState.CRASHED, detail)
            self._retry_review(record, attempt, detail, verdict)
            return False
        finally:
            self.workspace.remove(assignment.tree)
        noted = started.review
        assert noted is not None
        started = self._move(
            started,
            AttemptState.SUBMITTED,
            "the review arrived",
            review=noted.model_copy(update={"verdict": found}),
            checks=verdict.checks,
        )
        self._move(started, AttemptState.ACCEPTED, "the review was kept")
        if found.approved:
            return True
        self._reject_review(record, attempt, found, verdict)
        return False

    def _start_review(self, task_id: str, attempt: AttemptRecord, candidate: str) -> AttemptRecord:
        task = self._task(task_id)
        now = self.clock()
        attempts = self.records.attempts(self.run_id, task_id)
        number = max(each.number for each in attempts) + 1
        worked = attempt_route_policy(attempt, task.route_policy)
        policy = review_policy(worked)
        started = AttemptRecord(
            schema_version="1.0",
            run_id=self.run_id,
            task_id=task_id,
            attempt_id=f"{task_id}-{number}",
            number=number,
            input_revision=self.revision,
            state=AttemptState.CLAIMED,
            version=0,
            holder=HOLDER,
            fencing_token=attempt.fencing_token,
            base_commit=attempt.base_commit,
            route_policy=policy,
            rung=attempt.rung,
            review=ReviewRecord(
                subject=attempt.attempt_id,
                candidate=candidate,
                reviewer_model=model_of(policy),
                worker_model=model_of(worked),
            ),
            updated_at=now,
        )
        self.records.create(started)
        return self._move(started, AttemptState.RUNNING, "the review started")

    def _review_assignment(
        self, started: AttemptRecord, attempt: AttemptRecord, candidate: str, verdict: Verdict
    ) -> Assignment:
        task = self._task(started.task_id)
        checks = [f"- {item.check_id}: {item.outcome.value}" for item in verdict.checks]
        showing = "\n\n".join(
            [
                changed_text(self.workspace, attempt.base_commit, candidate),
                "Checks:\n" + "\n".join(checks),
                "Diff:\n" + patch_text(self.workspace, attempt.base_commit, candidate),
            ]
        )
        assert started.route_policy is not None
        return Assignment(
            run_id=self.run_id,
            task=task,
            attempt_id=started.attempt_id,
            number=started.number,
            route_policy=started.route_policy,
            rung=started.rung,
            base_commit=attempt.base_commit,
            tree=self.workspace.export(candidate, started.attempt_id),
            brief=self.brief,
            showing=showing,
            environment_note=note_of(task.environment, self.installed.get(task.environment)),
            dependencies=self.installed,
        )

    def _end_review(self, started: AttemptRecord, state: AttemptState, detail: str) -> None:
        self._move(
            started,
            state,
            detail,
            failure_category=FailureCategory.INFRASTRUCTURE,
            detail=detail,
        )

    def _retry_review(
        self, record: TaskRecord, attempt: AttemptRecord, detail: str, verdict: Verdict
    ) -> None:
        """The review ended with no verdict: the candidate stays open and the task goes back to
        ready, under the bounds and backoff of an infrastructure retry, to be checked and reviewed
        again."""
        if not self.enduring and record.infrastructure_retries >= (
            self.manifest.execution.max_infrastructure_retries
        ):
            self._reject(attempt, FailureCategory.INFRASTRUCTURE, detail, verdict)
        self._retry_infrastructure(record.model_copy(update={"blocker": detail}), detail)

    def _reject_review(
        self, record: TaskRecord, attempt: AttemptRecord, found: ReviewVerdict, verdict: Verdict
    ) -> None:
        """Turn a rejected candidate down and send its findings to the next attempt, or on the
        third rejection of the task keep the candidate open and ask the owner."""
        detail = rejection_detail(found)
        attempts = self.records.attempts(self.run_id, record.task_id)
        if rejections(attempts) < REVIEW_REJECTIONS:
            self._reject(attempt, FailureCategory.REVIEW, detail, verdict)
            self._retry_or_stop(record, attempt, detail)
            return
        held = self._held(record.task_id)
        if not any(question.pending for question in held):
            listed = "\n".join(f"- {finding_text(item)}" for item in found.findings)
            body = (
                f"The review rejected task {record.task_id} {rejections(attempts)} times. "
                f"On attempt {attempt.number} it found:\n{listed}"
            )
            self._ask(
                [
                    controller_question(
                        record.task_id,
                        attempt.number,
                        record.run_id,
                        held,
                        body,
                        QuestionKind.OTHER,
                        (ACCEPT_AS_IS, STOP),
                        self.clock(),
                        attempt_id=attempt.attempt_id,
                        tail=REVIEW_NOTE,
                    )
                ]
            )
        blocker = f"the review rejected it {rejections(attempts)} times"
        self._move(record, TaskState.BLOCKED, blocker, blocker=blocker)

    def _owner_accepted(self, task_id: str, attempt: AttemptRecord) -> bool:
        """Whether the owner answered the question about this candidate with the choice that
        accepts it as it is."""
        return any(
            question.attempt_id == attempt.attempt_id and question.answer == ACCEPT_AS_IS
            for question in self._held(task_id)
        )

    def _accept_as_is(self, record: TaskRecord, attempt: AttemptRecord) -> None:
        """Accept the candidate the review rejected, on the checks it already passed."""
        result = attempt.result
        assert result is not None
        assert result.candidate_commit is not None
        candidate = result.candidate_commit
        passed = next(
            (
                each.checks
                for each in reversed(self.records.attempts(self.run_id, record.task_id))
                if each.review is not None and each.review.subject == attempt.attempt_id
            ),
            (),
        )
        record = self._move(record, TaskState.VERIFYING, "the owner accepted the candidate")
        try:
            merged = self._merged(record.task_id, candidate)
        except GitError as error:
            self._turn_down(record, attempt, error)
            return
        if merged is None:
            detail = f"the candidate conflicts with the run branch at {self._candidate().head}"
            self._reject(attempt, FailureCategory.SEMANTIC, detail)
            self._block(record, detail)
            return
        self._keep_logs(attempt, passed)
        attempt = self._move(
            attempt,
            AttemptState.ACCEPTED,
            OWNER_ACCEPTED,
            VERIFIER,
            (f"candidate:{merged.head}",),
            checks=stamped(self.fingerprints, passed, self.install_digests()),
        )
        self._integrate(attempt, candidate, merged)
        self._accept_task(record, candidate)
