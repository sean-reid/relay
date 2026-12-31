"""Carry one queued run through its tasks on this machine, one attempt at a time."""

import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from relay_controller import feedback
from relay_controller.attempt_cancel import ending_on_cancel
from relay_controller.busy import exclusive
from relay_controller.candidate_scan import CandidateScan
from relay_controller.check_result import is_sandbox_failure
from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.closing import VERIFIER
from relay_controller.control import CANCEL_ATTEMPT, Wishes
from relay_controller.crashes import (
    CRASHED,
    DISK_FULL_ATTEMPT,
    DISK_FULL_CHECKS,
    DISK_SHORT_ATTEMPT,
    MAX_DISK_HOLDS,
    DiskFullError,
    crash_detail,
    host_disk_full,
    seen_short,
    too_often_short,
    unattributed,
)
from relay_controller.defaults import take_defaults
from relay_controller.deps_types import DependencyError, DependencyOutageError, Prepare, refused
from relay_controller.dockerio import SandboxError
from relay_controller.enduring import Enduring
from relay_controller.environments import note_of
from relay_controller.held import read_store
from relay_controller.hints import claim_hints, unclaimed
from relay_controller.holds import owes_stop
from relay_controller.identity import PLACEHOLDER, CommitIdentity
from relay_controller.kept import awaiting_checks, unchecked
from relay_controller.lean_cache import one_audit, used_by
from relay_controller.lean_checks import warm_lean
from relay_controller.lean_reuse import stamped
from relay_controller.notices import FileNotifier, Notifier
from relay_controller.orphans import remove_attempt
from relay_controller.questions import classified, gave_up, heal, workability
from relay_controller.reviewing import Reviewing
from relay_controller.run_holds import INSTALL, WARM
from relay_controller.sandbox_labels import attempt_key, attempting
from relay_controller.sentences import (
    SATISFIED_EARLIER,
    STOPPED_MID_ATTEMPT,
    STOPPED_OPEN,
    conflicts,
)
from relay_controller.session import (
    CARRIED,
    HELD,
    HOLDER,
    ControllerError,
    RetryError,
    run_branch,
    spent,
)
from relay_controller.splitting import Splitting
from relay_controller.stopped import DEPENDANT_CANCELLED
from relay_controller.stopping import EXPIRING, Stopping
from relay_controller.taking_over import TakingOver
from relay_controller.verify import (
    Verdict,
    protected_reach,
    verify,
)
from relay_controller.worker import Assignment, AttemptHeldError, Worker
from relay_controller.workspace import Workspace, WorkspaceError
from relay_domain.acceptance import CheckOutcome
from relay_domain.leases import FencedError, claim, require_acceptable_submission
from relay_domain.manifest import Task
from relay_domain.results import ResultStatus, SubmittedResult, TaskResult
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState, is_terminal
from relay_domain.tasks import AttemptRecord, TaskRecord, attempt_route_policy
from relay_store.bundles import Bundles
from relay_store.control import ControlRecords
from relay_store.evidence import EvidenceStore, FileEvidence
from relay_store.gitio import GitError
from relay_store.inputs import Inputs
from relay_store.notes import NoteRecords
from relay_store.records import Records
from relay_store.scratch import Scratch

ACCEPTED = "every check passed and it merged into the run branch"

__all__ = ["CARRIED", "ControllerError", "carry", "run_branch"]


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
    enduring: bool = False,
    notifier: Notifier | None = None,
    pace: Callable[[RunRecord], bool] | None = None,
    control: ControlRecords | None = None,
    dependencies: Prepare | None = None,
    bundles: Bundles | None = None,
    notes: NoteRecords | None = None,
) -> RunRecord:
    """Work a run until it needs publishing, needs its owner, or cannot go on.

    A run that was interrupted is picked up where its records say it stopped. A run in
    needs_input is resumed once a blocked task has all its questions answered, and otherwise
    left as it is. A run with a
    held-out check is refused unless its worker and checks both run in containers, or
    `scripted` accepts that they do not.

    With `enduring`, an infrastructure failure never fails a task: it returns to ready and
    waits out a backoff, and `notifier` hears when it keeps failing. A run whose only ready
    tasks are backing off is returned as it is, still running; `wake` says when to come back.

    `ControllerError` propagates to the caller.

    A running run past its deadline, counted from the questions it holds, has its open tasks
    cancelled and ends through the usual rules; accepted work is kept. A run in verifying or
    publishing has no deadline: its combined check retries without limit in the enduring mode.

    `pace` is asked, with the run record, before each attempt after the first of this call.
    When it returns true the call ends there, with every record settled, and the run as it is.

    `control` holds what the owner asked. A pause or cancel is applied before anything starts,
    before each attempt, and as the call ends; a pause that arrives during an attempt lets the
    attempt finish, a cancel discards its result. While the store is paused the call applies
    what the owner asked of this run and does no work. Without `control` nothing is asked.
    """
    records.run(run_id)
    with exclusive(scratch.controller_lock(run_id), run_id):
        scratch.recover(run_id)
        wishes = Wishes(
            records,
            inputs,
            control,
            evidence or FileEvidence(scratch),
            notifier or FileNotifier(scratch.root),
            clock,
        )
        record = wishes.settle(run_id)
        if wishes.blocked(record) and not (
            record.state in EXPIRING
            and owes_stop(records, inputs, record, clock(), read_store(control))
        ):
            return record
        if record.state is RunState.NEEDS_INPUT:
            heal(records, record, clock())
            take_defaults(
                records,
                evidence or FileEvidence(scratch),
                workability(records, record).waiting,
                clock,
            )
        if not workability(records, record).workable:
            return record
        carried = _Session(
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
            enduring,
            notifier,
            pace,
            control,
            wishes,
            dependencies,
            bundles,
            notes,
        ).carry()
        return carried if control is None else wishes.settle(run_id)


def _recoverable(verdict: Verdict) -> bool:
    """Whether a rerun of the checks may reach a verdict: one was cut short, or the only faults
    are the sandbox's own."""
    if verdict.refuted:
        return False
    faults = [c for c in verdict.checks if c.outcome is CheckOutcome.ENVIRONMENT_ERROR]
    if not faults:
        return verdict.transient
    return all(is_sandbox_failure(c.detail) for c in faults)


class _Session(Stopping, Enduring, TakingOver, Splitting, Reviewing):
    def carry(self) -> RunRecord:
        self.require_secrecy()
        self._resume()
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
        if self._expiring():
            return self._carry_tasks()
        if (held := self._held_for_cuts()) is not None:
            return held
        entered = False
        try:
            with self.installs() as installed:
                entered = True
                self._clear_holds(INSTALL)
                self.bind(installed)
                return self._carry_tasks()
        except (DependencyError, DependencyOutageError) as error:
            if self._cut():
                return self.record
            if isinstance(error, DependencyError):
                return self._move_run(RunState.FAILED, refused(error))
            if not entered and (asked := self._held_by_disk(INSTALL, error)) is not None:
                return asked
            if seen_short(error) is not None:
                raise DiskFullError(f"dependencies could not be fetched: {error}") from error
            raise RetryError(
                f"dependencies could not be fetched: {error}", error.notice()
            ) from error
        except (DiskFullError, OSError) as error:
            if not entered and (asked := self._held_by_disk(INSTALL, error)) is not None:
                return asked
            raise

    def _expiring(self) -> bool:
        """Whether the run is past its deadline with work to stop, which needs no packages, so an
        outage of the registry cannot keep a run alive past it."""
        stored = {record.task_id: record for record in self.records.tasks(self.run_id)}
        if len(stored) < len(self.manifest.tasks):
            return self._past_deadline()
        if all(record.state is TaskState.ACCEPTED for record in stored.values()):
            return False
        return self._stopped_for_deadline() or self._past_deadline()

    @one_audit()
    def _carry_tasks(self) -> RunRecord:
        self._warn_if_identity_changed()
        self._prepare()

        def stop() -> bool:
            return self.wishes.blocked(self.record) or self._cut() or self._past_deadline()

        try:
            warm_lean(self._run_definitions(), self.runner, self.held_out, self._owners(), stop)
        except DiskFullError as error:
            if (asked := self._held_by_disk(WARM, error)) is not None:
                return asked
            raise
        if not stop():
            self._clear_holds(WARM)
        if (ended := self._take_over()) is not None:
            return ended
        self._reconcile()
        if self._stopped_for_deadline():
            return self._stop()
        stepped = False
        while (task := self._next()) is not None or self._backing_off():
            if self._past_deadline():
                return self._stop()
            if self.wishes.blocked(self.record) or self._cut():
                return self.record
            if task is None or (stepped and self._paused()):
                return self.record
            self._attempt(task)
            stepped = True
        if self.wishes.blocked(self.record) or self.held_plan:
            return self.record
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
        integrated = {(step.task_id, step.attempt_id) for step in self._candidate().integrated}
        for record in self._tasks().values():
            if record.state is TaskState.SPLITTING:
                self._resume_split(record)
            if record.state not in HELD:
                continue
            attempts = self._close_reviews(self.records.attempts(self.run_id, record.task_id))
            last = next((a for a in attempts if a.number == record.attempts), None)
            if last is None:
                self._retry_infrastructure(record, STOPPED_MID_ATTEMPT)
            elif last.state is AttemptState.ACCEPTED:
                self._finish(record, last, (last.task_id, last.attempt_id) in integrated)
            elif last.state is AttemptState.REJECTED:
                self._after_rejection(record, last)
            elif last.state is AttemptState.SUBMITTED and last.result and last.result.asks:
                detail = f"the worker needs the owner: {last.result.summary}"
                self._reject(last, FailureCategory.SEMANTIC, detail)
                self._put_to_owner(record, last, detail)
            elif unchecked(last) and last.result is not None:
                self._verify(record, self._task(record.task_id), last, last.result)
            elif (
                last.state is AttemptState.SUBMITTED
                and last.result
                and last.result.candidate_commit is None
            ):
                rejected = self._reject(last, FailureCategory.SEMANTIC, gave_up(last.result))
                self._after_rejection(record, rejected)
            else:
                if not is_terminal(last.state):
                    self._abandon(last)
                self._after_crash(record, STOPPED_MID_ATTEMPT)

    def _abandon(self, attempt: AttemptRecord) -> None:
        detail = STOPPED_OPEN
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
        verdict = Verdict(checks=attempt.checks)
        if result is not None and result.asks:
            self._put_to_owner(record, attempt, attempt.detail)
        elif result is not None and result.budget_spent:
            if attempt.failure_category is FailureCategory.INFRASTRUCTURE:
                self._retry_infrastructure(record, attempt.detail)
            else:
                self._out_of_budget(record, attempt, attempt.detail)
        elif verdict.passed:
            self._block(record, attempt.detail)
        elif verdict.transient:
            if verdict.base_cut:
                record = record.model_copy(update={"base_cuts": record.base_cuts + 1})
            if not self._cut_too_often(record, attempt.detail, kept=False):
                self._retry_infrastructure(record, attempt.detail)
        elif attempt.failure_category is FailureCategory.INFRASTRUCTURE:
            self._unfit(record, attempt.detail)
        else:
            self._retry_semantic(record, attempt.detail)

    def _next(self) -> TaskRecord | None:
        self._settle_splits()
        tasks = self._tasks()
        now = self.clock()
        for task in self._every_task():
            record = tasks[task.id]
            if record.state is TaskState.PENDING and all(
                tasks[dependency].state is TaskState.ACCEPTED for dependency in task.depends_on
            ):
                tasks[task.id] = self._move(
                    record, TaskState.READY, "its dependencies are accepted"
                )
        return next(
            (tasks[task.id] for task in self._every_task() if self._startable(tasks[task.id], now)),
            None,
        )

    def _attempt(self, record: TaskRecord) -> None:
        task = self._task(record.task_id)
        waiting = awaiting_checks(record, self.records.attempts(self.run_id, task.id))
        if waiting is not None:
            self._verify_again(record, task, waiting)
            return
        base = self._base(task)
        if base is None:
            self._block(record, "its dependencies conflict with each other")
            return
        now = self.clock()
        lease = claim(
            record.lease, HOLDER, now, timedelta(hours=self.manifest.execution.max_attempt_hours)
        )
        attempts_so_far = self.records.attempts(self.run_id, task.id)
        number = max([record.attempts, *(a.number for a in attempts_so_far)]) + 1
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
            route_policy=self._route_policy(record, task),
            rung=record.rung,
            updated_at=now,
        )
        self.records.create(attempt)
        attempt = self._move(attempt, AttemptState.RUNNING, "the worker started")

        with self._cancellable(attempt):
            self._carry_out(record, task, attempt, base, number)

    @contextmanager
    def _cancellable(self, attempt: AttemptRecord) -> Iterator[None]:
        """Mark `attempt` live in this process, and remove its containers if the owner cancels the
        run before the block ends."""
        key = attempt_key(self.run_id, attempt.attempt_id)
        with (
            attempting(key),
            ending_on_cancel(
                lambda: self.wishes.cancelling(self.run_id), lambda: remove_attempt(key)
            ),
        ):
            yield

    def _carry_out(
        self, record: TaskRecord, task: Task, attempt: AttemptRecord, base: str, number: int
    ) -> None:
        attempts = self.records.attempts(self.run_id, task.id)
        told = unclaimed(self.records, self.run_id, task.id)
        tree = self.workspace.checkout(base, attempt.attempt_id)
        assignment = Assignment(
            run_id=self.run_id,
            task=task,
            attempt_id=attempt.attempt_id,
            number=number,
            route_policy=attempt_route_policy(attempt, task.route_policy),
            rung=attempt.rung,
            base_commit=base,
            tree=tree,
            brief=self.brief,
            can_split=self._can_split(record, task, attempts),
            feedback=feedback.history(attempts),
            notes=feedback.notes(attempts),
            answers=self._answers(task.id),
            hints=tuple(h.text for h in told),
            environment_note=note_of(task.environment, self.installed.get(task.environment)),
            protected=protected_reach(task, self._run_definitions(), self.held_out),
            dependencies=self.installed,
        )
        try:
            result = self.worker.work(assignment)
        except AttemptHeldError as error:
            if str(error) == DISK_FULL_ATTEMPT and record.disk_holds >= MAX_DISK_HOLDS:
                detail = f"{CRASHED}the disk was full {record.disk_holds} times in a row"
                self._move(
                    attempt,
                    AttemptState.CRASHED,
                    detail,
                    failure_category=FailureCategory.INFRASTRUCTURE,
                    detail=detail,
                )
                self._after_crash(record, detail)
                return
            held = record.disk_holds + (str(error) == DISK_FULL_ATTEMPT)
            short = record.short_holds + (str(error) == DISK_SHORT_ATTEMPT)
            stopped = too_often_short(short)
            self._move(
                attempt,
                AttemptState.CANCELLED,
                str(error),
                failure_category=FailureCategory.INFRASTRUCTURE,
                detail=str(error),
            )
            if stopped:
                self._block(record, stopped)
                return
            self._move(
                record,
                TaskState.READY,
                f"waiting: {error}",
                disk_holds=held,
                short_holds=short,
                blocker=str(error),
            )
            return
        except Exception as error:
            detail = crash_detail(error)
            cancelled = self.wishes.cancelling(self.run_id)
            self._move(
                attempt,
                AttemptState.CANCELLED if cancelled else AttemptState.CRASHED,
                CANCEL_ATTEMPT if cancelled else detail,
                failure_category=FailureCategory.INFRASTRUCTURE,
                detail=detail,
            )
            if not cancelled:
                self._after_crash(record, detail)
            return
        finally:
            self.workspace.remove(tree)
        claim_hints(self.records, told, attempt.attempt_id, self.clock())
        if self.wishes.cancelling(self.run_id):
            self._move(attempt, AttemptState.CANCELLED, CANCEL_ATTEMPT)
            return
        self._receive(task, record, attempt, result)

    def _verify_again(self, record: TaskRecord, task: Task, attempt: AttemptRecord) -> None:
        """Run the checks on a kept candidate again. No attempt starts and nothing is reserved."""
        lease = claim(
            record.lease,
            HOLDER,
            self.clock(),
            timedelta(hours=self.manifest.execution.max_attempt_hours),
        )
        record = self._move(
            record,
            TaskState.RUNNING,
            f"checking attempt {attempt.number} again",
            lease=lease,
            blocker="",
        )
        if self.wishes.cancelling(self.run_id) or attempt.result is None:
            self._move(attempt, AttemptState.CANCELLED, CANCEL_ATTEMPT)
            return
        with self._cancellable(attempt):
            if self._owner_accepted(task.id, attempt):
                self._accept_as_is(record, attempt)
            else:
                self._verify(record, task, attempt, attempt.result)

    def _cut_too_often(self, record: TaskRecord, detail: str, kept: bool) -> bool:
        """In enduring mode, block the task for the owner when a snapshot check's run was cut
        short in `max_infrastructure_retries` plus one judgements in a row, and say whether it did."""
        if (
            not self.enduring
            or record.base_cuts <= self.manifest.execution.max_infrastructure_retries
        ):
            return False
        reason = f"a snapshot check was cut short {record.base_cuts} times in a row: {detail}"
        (self._block_kept if kept else self._block)(record, reason)
        return True

    def _await_checks(
        self, record: TaskRecord, attempt: AttemptRecord, detail: str, verdict: Verdict
    ) -> None:
        """A kept candidate's checks reached no verdict. A transient failure, or a sandbox that
        failed, leaves the attempt open and the task ready to check it again under the bounds and
        backoff of an infrastructure retry, with the reason as its blocker. Any other fault, one
        no rerun mends, blocks the task for the owner."""
        if not _recoverable(verdict):
            self._block_kept(record, detail)
            return
        if self._cut_too_often(record, detail, kept=True):
            return
        if not self.enduring and record.infrastructure_retries >= (
            self.manifest.execution.max_infrastructure_retries
        ):
            self._reject(attempt, FailureCategory.INFRASTRUCTURE, detail, verdict)
        self._retry_infrastructure(record.model_copy(update={"blocker": detail}), detail)

    def _receive(
        self, task: Task, record: TaskRecord, attempt: AttemptRecord, result: TaskResult
    ) -> None:
        result = classified(result)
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

        if result.asks:
            detail = f"the worker needs the owner: {result.summary}"
            self._reject(attempt, FailureCategory.SEMANTIC, detail)
            self._put_to_owner(record, attempt, detail)
            return
        if result.status is ResultStatus.FAILED or result.candidate_commit is None:
            detail = gave_up(result)
            self._reject(attempt, FailureCategory.SEMANTIC, detail)
            if result.too_big and self._split(record, detail):
                return
            if result.budget_spent:
                self._out_of_budget(record, attempt, detail)
            else:
                self._retry_semantic(record, detail)
            return

        self._verify(record, task, attempt, result)

    def _verify(
        self, record: TaskRecord, task: Task, attempt: AttemptRecord, result: TaskResult
    ) -> None:
        if result.candidate_commit is None:
            raise ControllerError(f"{attempt.attempt_id} has no candidate to verify")
        if record.state is TaskState.RUNNING:
            record = self._move(record, TaskState.VERIFYING, "a candidate was produced")
        definitions = self._checks(task.acceptance_checks)
        self._hold_lemmas()
        try:
            with used_by(self.run_id, task.id, self.notifier):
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
                    self.proved.get(task.id, frozenset()),
                )
        except GitError as error:
            self._turn_down(record, attempt, error)
            return
        except (SandboxError, OSError, DependencyOutageError, DiskFullError) as error:
            if self._cut():
                self._hold_for_cut(record)
                return
            if isinstance(error, DiskFullError) or host_disk_full(error, self.directory):
                held = self._wait_for_disk(record, attempt, error)
                if held is None:
                    return
                raise held from error
            raise
        self._judge(record, attempt, result.candidate_commit, verdict)

    def _wait_for_disk(
        self, record: TaskRecord, attempt: AttemptRecord, error: Exception
    ) -> DiskFullError | None:
        """The checks could not run for want of disk space: the task goes back to ready with
        nothing counted, a kept candidate stays open to be checked again, and the step ends. A
        short disk nothing accounts for is bounded apart: too many in a row block the task.
        After MAX_DISK_HOLDS holds in a row with no verdict between, the next counts as an
        infrastructure retry and returns None, so a task that fills the disk itself still ends."""
        detail = f"{DISK_FULL_CHECKS}: {error}"
        if not spent(attempt):
            self._reject(attempt, FailureCategory.INFRASTRUCTURE, detail)
        counted = not unattributed(error)
        short = record.short_holds + (not counted)
        if stopped := too_often_short(short):
            (self._block_kept if spent(attempt) else self._block)(record, stopped)
            return None
        if counted and record.disk_holds >= MAX_DISK_HOLDS:
            self._retry_infrastructure(record.model_copy(update={"blocker": detail}), detail)
            return None
        self._move(
            record,
            TaskState.READY,
            f"waiting: {detail}",
            blocker=detail,
            disk_holds=record.disk_holds + counted,
            short_holds=short,
        )
        return DiskFullError(detail)

    def _judge(
        self, record: TaskRecord, attempt: AttemptRecord, candidate: str, verdict: Verdict
    ) -> None:
        if not verdict.passed and self._cut():
            self._hold_for_cut(record)
            return
        record = record.model_copy(
            update={"base_cuts": record.base_cuts + 1 if verdict.base_cut else 0}
        )
        if verdict.refuted or (verdict.passed and not self._task(record.task_id).change):
            record = record.model_copy(update={"disk_holds": 0, "short_holds": 0})
        if verdict.refuted:
            detail = self._ran_out(attempt, verdict.summary)
            self._reject(attempt, FailureCategory.SEMANTIC, detail, verdict)
            self._retry_or_stop(record, attempt, detail)
            return
        if not verdict.passed:
            detail = f"the checks could not be run to a verdict: {verdict.summary}"
            if spent(attempt):
                self._await_checks(record, attempt, detail, verdict)
                return
            self._reject(attempt, FailureCategory.INFRASTRUCTURE, detail, verdict)
            if verdict.transient:
                if not self._cut_too_often(record, detail, kept=False):
                    self._retry_infrastructure(record, detail)
            elif verdict.handoff_error:
                self._block(record, detail)
            else:
                self._unfit(record, detail)
            return
        try:
            merged = self._merged(record.task_id, candidate)
        except GitError as error:
            self._turn_down(record, attempt, error)
            return
        if merged is None:
            detail = self._ran_out(attempt, conflicts(self._candidate().head))
            self._reject(attempt, FailureCategory.SEMANTIC, detail, verdict)
            if spent(attempt):
                self._out_of_budget(record, attempt, detail)
            else:
                self._block(record, detail)
            return
        if not self._review_passed(record, attempt, candidate, verdict):
            return
        self._keep_logs(attempt, verdict.checks)
        attempt = self._move(
            attempt,
            AttemptState.ACCEPTED,
            SATISFIED_EARLIER if verdict.satisfied_earlier else ACCEPTED,
            VERIFIER,
            (f"candidate:{merged.head}",),
            checks=stamped(self.fingerprints, verdict.checks, self.install_digests()),
            satisfied_earlier=verdict.satisfied_earlier,
            **({"detail": SATISFIED_EARLIER} if verdict.satisfied_earlier else {}),
        )
        self._integrate(attempt, candidate, merged)
        self._accept_task(record, candidate)

    def _stop(self) -> RunRecord:
        self._stop_for_deadline()
        return self._conclude()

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
                self._move(record, TaskState.CANCELLED, DEPENDANT_CANCELLED)
        target = RunState.INCOMPLETE if TaskState.ACCEPTED in states else RunState.FAILED
        return self._move_run(target, self._reason_ended(failed))
