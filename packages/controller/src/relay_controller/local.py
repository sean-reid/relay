"""Carry one queued run through its tasks on this machine, one attempt at a time."""

import contextlib
import fcntl
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from relay_controller.candidate_scan import CandidateScan
from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.identity import PLACEHOLDER, CommitIdentity
from relay_controller.session import (
    HELD,
    HOLDER,
    VERIFIER,
    ControllerError,
    Session,
    run_branch,
)
from relay_controller.verify import (
    Verdict,
    all_passed,
    checked,
    describe,
    held_out_problems,
    protected_problems,
    record_held_out_paths,
    reserved_problems,
    verify,
)
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace, WorkspaceError
from relay_domain.acceptance import CheckDefinition
from relay_domain.leases import FencedError, claim, require_acceptable_submission
from relay_domain.manifest import Task
from relay_domain.results import ResultStatus, SubmittedResult, TaskResult
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState, is_terminal
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.evidence import EvidenceStore
from relay_store.gitio import GitError
from relay_store.inputs import Inputs
from relay_store.records import Records
from relay_store.scratch import Scratch

__all__ = ["CARRIED", "ControllerError", "carry", "run_branch"]

CARRIED = (RunState.QUEUED, RunState.RUNNING, RunState.VERIFYING)


def carry(
    records: Records,
    inputs: Inputs,
    scratch: Scratch,
    run_id: str,
    make_worker: Callable[[Workspace], Worker],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    runner: CheckRunner = LOCAL,
    identity: CommitIdentity = PLACEHOLDER,
    candidate_scan: CandidateScan | None = None,
    scripted: bool = False,
    evidence: EvidenceStore | None = None,
) -> RunRecord:
    """Work a run until it needs publishing, needs its owner, or cannot go on.

    A run that was interrupted is picked up where its records say it stopped. A run with a
    held-out check is refused unless its worker and checks both run in containers, or
    `scripted` accepts that they do not.
    """
    records.run(run_id)
    with _exclusive(scratch.controller_lock(run_id), run_id):
        scratch.recover(run_id)
        record = records.run(run_id)
        if record.state not in CARRIED:
            return record
        return _Session(
            records,
            inputs,
            scratch,
            record,
            make_worker,
            clock,
            runner,
            identity,
            candidate_scan,
            scripted,
            evidence,
        ).carry()


@contextlib.contextmanager
def _exclusive(path: Path, run_id: str) -> Iterator[None]:
    """One controller per run: a second one fails at once instead of waiting."""
    with path.open("ab") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ControllerError(f"run {run_id} is already being carried") from None
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)


class _Session(Session):
    def carry(self) -> RunRecord:
        self.require_secrecy()
        if self.record.state is RunState.QUEUED:
            self._move_run(RunState.RUNNING, "local capacity is free")
        try:
            bundle = self.inputs.input_file(self.revision, "source.bundle")
            self.workspace.import_bundle(bundle, self.record.source_commit)
        except (WorkspaceError, GitError) as error:
            return self._move_run(RunState.FAILED, f"the source could not be recovered: {error}")
        try:
            conflicts = self.source_problems()
        except GitError as error:
            return self._move_run(
                RunState.FAILED, f"git could not list the source tree for held-out files: {error}"
            )
        if conflicts:
            return self._move_run(
                RunState.FAILED, f"held-out files would reach the worker: {'; '.join(conflicts)}"
            )
        self._warn_if_identity_changed()
        self._prepare()
        self._reconcile()
        while (task := self._next()) is not None:
            self._attempt(task)
        return self._conclude()

    def _warn_if_identity_changed(self) -> None:
        head = self.workspace.ref(run_branch(self.run_id))
        if head is None or head == self.record.source_commit:
            return
        earlier = self.workspace.author(head)
        if earlier != str(self.workspace.identity):
            print(
                f"run {self.run_id}: commits so far are by {earlier}, new ones will be by "
                f"{self.workspace.identity}",
                file=sys.stderr,
            )

    def _reconcile(self) -> None:
        """Settle attempts an interrupted controller left open."""
        integrated = {step.attempt_id for step in self._candidate().integrated}
        for record in self._tasks().values():
            if record.state not in HELD:
                continue
            attempts = self.records.attempts(self.run_id, record.task_id)
            last = attempts[-1] if attempts and attempts[-1].number == record.attempts else None
            if last is None:
                self._retry_infrastructure(record, "the controller stopped mid-attempt")
            elif last.state is AttemptState.ACCEPTED:
                self._finish(record, last, last.attempt_id in integrated)
            elif last.state is AttemptState.REJECTED:
                self._after_rejection(record, last)
            else:
                if not is_terminal(last.state):
                    self._abandon(last)
                self._retry_infrastructure(record, "the controller stopped mid-attempt")

    def _abandon(self, attempt: AttemptRecord) -> None:
        detail = "the controller stopped while this attempt was open"
        target = (
            AttemptState.FENCED if attempt.state is AttemptState.SUBMITTED else AttemptState.CRASHED
        )
        self._move(
            attempt,
            target,
            detail,
            failure_category=FailureCategory.INFRASTRUCTURE,
            detail=detail,
        )

    def _finish(self, record: TaskRecord, attempt: AttemptRecord, integrated: bool) -> None:
        """Carry an accepted attempt through the steps its interrupted controller had left."""
        result = attempt.result
        if result is None or result.candidate_commit is None:
            raise ControllerError(f"{attempt.attempt_id} was accepted without a candidate")
        if not integrated:
            merged = self._merged(record.task_id, result.candidate_commit)
            if merged is None:
                raise ControllerError(f"{attempt.attempt_id} no longer merges into the run branch")
            self._integrate(attempt, result.candidate_commit, merged)
        self._accept_task(record, result.candidate_commit)

    def _after_rejection(self, record: TaskRecord, attempt: AttemptRecord) -> None:
        """Take the step a rejection calls for, as the interrupted controller would have."""
        result = attempt.result
        asks_owner = result is not None and (
            result.status is ResultStatus.BLOCKED or result.needs_owner
        )
        verdict = Verdict(checks=attempt.checks)
        if asks_owner or verdict.passed:
            self._block(record, attempt.detail)
        elif verdict.transient:
            self._retry_infrastructure(record, attempt.detail)
        elif attempt.failure_category is FailureCategory.INFRASTRUCTURE:
            self._block(record, attempt.detail)
        else:
            self._retry_semantic(record, attempt.detail)

    def _next(self) -> TaskRecord | None:
        tasks = self._tasks()
        for task in self.manifest.tasks:
            record = tasks[task.id]
            if record.state is TaskState.PENDING and all(
                tasks[dependency].state is TaskState.ACCEPTED for dependency in task.depends_on
            ):
                tasks[task.id] = self._move(
                    record, TaskState.READY, "its dependencies are accepted"
                )
        return next(
            (
                tasks[task.id]
                for task in self.manifest.tasks
                if tasks[task.id].state is TaskState.READY
            ),
            None,
        )

    def _base(self, task: Task) -> str | None:
        """The source commit plus the accepted commit of each dependency."""
        base: str | None = self.record.source_commit
        tasks = self._tasks()
        for dependency in task.depends_on:
            accepted = tasks[dependency].accepted_commit
            if base is None or accepted is None:
                return None
            base = self.workspace.merge(base, accepted, f"relay: base for {task.id}")
        return base

    def _attempt(self, record: TaskRecord) -> None:
        task = self.manifest.task(record.task_id)
        base = self._base(task)
        if base is None:
            self._move(
                record,
                TaskState.BLOCKED,
                "its dependencies conflict with each other",
                blocker="its dependencies conflict with each other",
            )
            return
        now = self.clock()
        lease = claim(
            record.lease, HOLDER, now, timedelta(hours=self.manifest.execution.max_attempt_hours)
        )
        number = record.attempts + 1
        record = self._move(
            record,
            TaskState.RUNNING,
            f"attempt {number} claimed",
            attempts=number,
            lease=lease,
            blocker="",
        )
        attempt = AttemptRecord(
            schema_version="1.0",
            run_id=self.run_id,
            task_id=task.id,
            attempt_id=f"{task.id}-{number}",
            number=number,
            input_revision=self.revision,
            state=AttemptState.CLAIMED,
            version=0,
            holder=HOLDER,
            fencing_token=lease.fencing_token,
            base_commit=base,
            updated_at=now,
        )
        self.records.create(attempt)
        attempt = self._move(attempt, AttemptState.RUNNING, "the worker started")

        tree = self.workspace.checkout(base, attempt.attempt_id)
        assignment = Assignment(
            run_id=self.run_id,
            task=task,
            attempt_id=attempt.attempt_id,
            number=number,
            base_commit=base,
            tree=tree,
            brief=self.brief,
            feedback=self._feedback(task.id),
        )
        try:
            result = self.worker.work(assignment)
        except Exception as error:
            detail = f"the worker crashed: {error}"
            self._move(
                attempt,
                AttemptState.CRASHED,
                detail,
                failure_category=FailureCategory.INFRASTRUCTURE,
                detail=detail,
            )
            self._retry_infrastructure(record, detail)
            return
        finally:
            self.workspace.remove(tree)
        self._receive(task, record, attempt, result)

    def _feedback(self, task_id: str) -> tuple[str, ...]:
        attempts = self.records.attempts(self.run_id, task_id)
        return tuple(attempt.detail for attempt in attempts if attempt.detail)

    def _receive(
        self, task: Task, record: TaskRecord, attempt: AttemptRecord, result: TaskResult
    ) -> None:
        submitted = SubmittedResult(
            run_id=self.run_id,
            task_id=task.id,
            attempt_id=attempt.attempt_id,
            holder=attempt.holder,
            fencing_token=attempt.fencing_token,
            input_revision=self.revision,
            result=result,
        )
        try:
            require_acceptable_submission(
                self._tasks()[task.id].lease,
                submitted,
                self.clock(),
                run_id=self.run_id,
                task_id=task.id,
                attempt_id=attempt.attempt_id,
                expected_revision=self.revision,
            )
        except FencedError as error:
            self._move(
                attempt,
                AttemptState.FENCED,
                str(error),
                failure_category=FailureCategory.TIMEOUT,
                detail=str(error),
            )
            self._retry_infrastructure(record, str(error))
            return
        attempt = self._move(attempt, AttemptState.SUBMITTED, "the result arrived", result=result)

        if result.status is ResultStatus.BLOCKED or result.needs_owner:
            detail = f"the worker needs the owner: {result.summary}"
            self._reject(attempt, FailureCategory.SEMANTIC, detail)
            self._block(record, detail)
            return
        if result.status is ResultStatus.FAILED or result.candidate_commit is None:
            detail = f"the worker gave up: {result.summary}"
            self._reject(attempt, FailureCategory.SEMANTIC, detail)
            self._retry_semantic(record, detail)
            return

        record = self._move(record, TaskState.VERIFYING, "a candidate was produced")
        definitions = [self.acceptance.check(check_id) for check_id in task.acceptance_checks]
        try:
            verdict = verify(
                self.workspace,
                task,
                attempt.base_commit,
                result.candidate_commit,
                definitions,
                f"verify-{attempt.attempt_id}",
                self.directory,
                f"tasks/{task.id}/attempts/{attempt.number}/checks",
                self._run_definitions(),
                self.runner,
                self.candidate_scan,
                self.held_out,
            )
        except GitError as error:
            self._turn_down(record, attempt, error)
            return
        self._judge(record, attempt, result.candidate_commit, verdict)

    def _turn_down(self, record: TaskRecord, attempt: AttemptRecord, error: GitError) -> None:
        detail = f"git could not process the candidate: {error}"
        self._reject(attempt, FailureCategory.SEMANTIC, detail)
        self._retry_semantic(record, detail)

    def _judge(
        self, record: TaskRecord, attempt: AttemptRecord, candidate: str, verdict: Verdict
    ) -> None:
        if verdict.refuted:
            self._reject(attempt, FailureCategory.SEMANTIC, verdict.summary, verdict)
            self._retry_semantic(record, verdict.summary)
            return
        if not verdict.passed:
            detail = f"the checks could not be run to a verdict: {verdict.summary}"
            self._reject(attempt, FailureCategory.INFRASTRUCTURE, detail, verdict)
            if verdict.transient:
                self._retry_infrastructure(record, detail)
            else:
                self._block(record, detail)
            return
        try:
            merged = self._merged(record.task_id, candidate)
        except GitError as error:
            self._turn_down(record, attempt, error)
            return
        if merged is None:
            detail = f"the candidate conflicts with the run branch at {self._candidate().head}"
            self._reject(attempt, FailureCategory.SEMANTIC, detail, verdict)
            self._block(record, detail)
            return
        attempt = self._move(
            attempt,
            AttemptState.ACCEPTED,
            "every check passed and it merged into the run branch",
            VERIFIER,
            (f"candidate:{merged.head}",),
            checks=verdict.checks,
        )
        self._integrate(attempt, candidate, merged)
        self._accept_task(record, candidate)

    def _accept_task(self, record: TaskRecord, candidate: str) -> None:
        if record.state is TaskState.RUNNING:
            record = self._move(record, TaskState.VERIFYING, "a candidate was produced")
        self._move(
            record,
            TaskState.ACCEPTED,
            "its attempt was accepted",
            VERIFIER,
            accepted_commit=candidate,
        )

    def _conclude(self) -> RunRecord:
        tasks = self._tasks()
        states = [record.state for record in tasks.values()]
        if all(state is TaskState.ACCEPTED for state in states):
            return self._combined()
        blocked = [
            task_id for task_id, record in tasks.items() if record.state is TaskState.BLOCKED
        ]
        if blocked:
            return self._move_run(RunState.NEEDS_INPUT, f"blocked tasks: {', '.join(blocked)}")
        failed = [task_id for task_id, record in tasks.items() if record.state is TaskState.FAILED]
        for record in tasks.values():
            if record.state in (TaskState.PENDING, TaskState.READY):
                self._move(record, TaskState.CANCELLED, "a task it depends on failed")
        target = RunState.INCOMPLETE if TaskState.ACCEPTED in states else RunState.FAILED
        return self._move_run(target, f"failed tasks: {', '.join(failed)}")

    def _run_definitions(self) -> list[CheckDefinition]:
        definitions: dict[str, CheckDefinition] = {}
        for task in self.manifest.tasks:
            for check_id in task.acceptance_checks:
                definitions.setdefault(check_id, self.acceptance.check(check_id))
        return list(definitions.values())

    def _combined(self) -> RunRecord:
        if self.record.state is RunState.RUNNING:
            self._move_run(RunState.VERIFYING, "every task was accepted")
        candidate = self._candidate()
        definitions = self._run_definitions()
        try:
            changed = self.workspace.changed_paths(self.record.source_commit, candidate.head)
            violations = (
                reserved_problems(changed)
                + protected_problems(changed, definitions)
                + held_out_problems(changed, self.held_out)
            )
            record_held_out_paths(changed, self.held_out, self.directory, "combined")
        except GitError as error:
            return self._move_run(
                RunState.FAILED, f"git could not process the combined candidate: {error}"
            )
        if not changed:
            return self._move_run(
                RunState.FAILED,
                f"the combined candidate changes nothing against the source commit "
                f"{self.record.source_commit}",
            )
        if violations:
            return self._move_run(
                RunState.FAILED,
                f"the combined candidate changed protected paths: {'; '.join(violations)}",
            )
        checks = checked(
            self.workspace,
            definitions,
            candidate.head,
            "combined",
            self.directory,
            "combined",
            self.runner,
            self.held_out,
        )
        self.records.save_candidate(candidate.model_copy(update={"checks": checks}))
        if all_passed(checks):
            return self._move_run(
                RunState.PUBLISHING,
                f"the combined candidate {candidate.head} passed every check",
                ("candidate.json",),
            )
        return self._move_run(
            RunState.FAILED,
            f"the combined candidate did not pass: {describe(checks)}",
            ("candidate.json",),
        )
