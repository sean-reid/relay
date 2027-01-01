"""The records, workspace, and moves a controller session shares across its steps."""

import contextlib
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, NamedTuple

from relay_controller import feedback
from relay_controller.bundling import keep_attempt_bundle, keep_bundle, keep_check_logs
from relay_controller.candidate_scan import CandidateScan
from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.closing import VERIFIER, let_go
from relay_controller.control import CONTROLLER, Wishes
from relay_controller.deps_source import CommitSource
from relay_controller.deps_types import NO_DEPENDENCIES, Installed, Prepare
from relay_controller.environments import names_in
from relay_controller.held import NOT_HELD, Held, hold_spans, read_store
from relay_controller.held_out import HeldOutFiles, collect, source_conflicts
from relay_controller.identity import PLACEHOLDER, CommitIdentity
from relay_controller.notices import FileNotifier, Notifier
from relay_controller.proved import failing_at_source
from relay_controller.sentences import (
    HELD_FOR_CUT_OFF,
    POOL_SPENT,
    POOL_UNREADABLE,
    REFUSAL_UNREAD,
    bad_change,
    both_models,
)
from relay_controller.verify import Verdict
from relay_controller.worker import HOST_STOPPED, HostStop, Worker
from relay_controller.workspace import Workspace
from relay_domain.acceptance import AcceptanceManifest, CheckDefinition, CheckOutcome
from relay_domain.commandline import relay_command
from relay_domain.deadline_stop import past_deadline
from relay_domain.escalation import FINISHED, EscalatedTask, pool_standing
from relay_domain.events import Actor
from relay_domain.fingerprint import check_fingerprints
from relay_domain.handoff_notes import brief_with_notes, protect
from relay_domain.loading import load_json
from relay_domain.manifest import Escalation, Task
from relay_domain.money import to_nanos
from relay_domain.notes import OriginKind
from relay_domain.opening import unlogged
from relay_domain.routes import can_escalate
from relay_domain.runs import RunRecord
from relay_domain.scopes import attempt_scope, budget_words, task_scope
from relay_domain.splitting import SplitPlan
from relay_domain.states import CARRIED as CARRIED
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_domain.tasks import (
    AttemptRecord,
    CandidateRecord,
    CheckRecord,
    Integration,
    TaskRecord,
)
from relay_store.bundles import Bundles, FileBundles
from relay_store.control import ControlRecords
from relay_store.evidence import EvidenceStore, FileEvidence
from relay_store.gitio import GitError
from relay_store.handoff_notes import proposal_id, propose_note, read_attached
from relay_store.inputs import Inputs
from relay_store.notes import NoteRecords
from relay_store.plans import added_of, every_task, plans_of
from relay_store.records import Records
from relay_store.scratch import Scratch
from relay_store.tally import Tally

HOLDER = "local-worker"
HELD = (TaskState.RUNNING, TaskState.VERIFYING)


def spent(attempt: AttemptRecord) -> bool:
    """Whether the attempt ended because a model budget refused its funds."""
    return attempt.result is not None and attempt.result.budget_spent


class ControllerError(Exception):
    pass


class RetryError(ControllerError):
    """A step that failed for a reason that goes away. `notice` is what the owner is told, in
    plain words, instead of the name of the exception."""

    def __init__(self, message: str, notice: str) -> None:
        super().__init__(message)
        self.notice = notice


class Merged(NamedTuple):
    head: str
    onto: str


def sealed(runner: object, worker: object) -> bool:
    """Whether both the checks and the worker run in containers, the only place held-out files stay secret."""
    return getattr(runner, "isolated", False) is True and getattr(worker, "isolated", False) is True


def run_branch(run_id: str) -> str:
    return f"refs/heads/relay/run/{run_id}"


class Session:
    def __init__(
        self,
        records: Records,
        inputs: Inputs,
        scratch: Scratch,
        record: RunRecord,
        make_worker: Callable[[Workspace], Worker],
        clock: Callable[[], datetime],
        runner: CheckRunner = LOCAL,
        identity: CommitIdentity = PLACEHOLDER,
        candidate_scan: CandidateScan | None = None,
        scripted: bool = False,
        evidence: EvidenceStore | None = None,
        enduring: bool = False,
        notifier: Notifier | None = None,
        pace: Callable[[RunRecord], bool] | None = None,
        control: ControlRecords | None = None,
        wishes: Wishes | None = None,
        dependencies: Prepare | None = None,
        bundles: Bundles | None = None,
        notes: NoteRecords | None = None,
    ) -> None:
        self.notes = notes
        self.dependencies = dependencies
        self.bundles = bundles or FileBundles(scratch)
        self.installed: dict[str, Installed] = {}
        self.kept: dict[str, str] = {}
        self.bound = False
        self.scripted = scripted
        self.enduring = enduring
        self.notifier = notifier or FileNotifier(scratch.root)
        self.pace = pace
        self.evidence = evidence or FileEvidence(scratch)
        self.wishes = wishes or Wishes(
            records, inputs, control, self.evidence, self.notifier, clock
        )
        self.tally = Tally(records, self.evidence, record)
        self.runner = runner
        self.candidate_scan = candidate_scan
        self.records = records
        self.inputs = inputs
        self.scratch = scratch
        self.record = record
        self.run_id = record.run_id
        self.revision = record.input_revision
        self.clock = clock
        self.manifest = inputs.manifest(self.revision)
        checks = inputs.input_file(self.revision, self.manifest.acceptance.checks_manifest)
        attached = read_attached(inputs, self.revision)
        self.acceptance = protect(
            AcceptanceManifest.model_validate(load_json(checks.read_text("utf-8"))), attached
        )
        self.proved = failing_at_source(inputs, self.revision, self.manifest, record.source_commit)
        index = inputs.index(self.revision)
        self.fingerprints = check_fingerprints(self.acceptance, index.files)
        self.held_out: HeldOutFiles = collect(
            self.acceptance, index, lambda path: inputs.input_file(self.revision, path)
        )
        self.brief = brief_with_notes(
            inputs.input_file(self.revision, self.manifest.brief).read_text("utf-8"), attached
        )
        self.directory = scratch.run_directory(self.run_id)
        self.workspace = Workspace(scratch.workspace(self.run_id), record.submitted_at, identity)
        self.worker = make_worker(self.workspace)

    def installs(self) -> contextlib.AbstractContextManager[dict[str, Installed]]:
        """The dependencies of the run's source commit, held in use until the block ends."""
        if self.dependencies is None:
            return contextlib.nullcontext({})

        source = CommitSource(self.workspace, self.record.source_commit)
        return self.dependencies(source, names_in(self.manifest, self.acceptance))

    def dependency_digest(self, environment: str) -> str:
        """The install digest of `environment` in this run: that of its install, that of the lock
        or committed copy it is left with, or the empty one when it has none. Only once the run's
        installs are bound."""
        assert self.bound, "the installs of the run are not bound"
        if (found := self.installed.get(environment)) is not None:
            return found.dependency_digest
        return self.kept.get(environment, NO_DEPENDENCIES)

    def install_digests(self) -> dict[str, str]:
        """The install digest of each check's environment, by check id, the checks the accepted
        plans add included; none until bound."""
        if not self.bound:
            return {}
        return {
            check.id: self.dependency_digest(check.environment)
            for check in (*self.acceptance.checks, *self._added().values())
        }

    def bind(self, installed: dict[str, Installed]) -> None:
        """Give the checks and the attempts of this run the installs."""
        self.installed = installed
        self.kept = dict(getattr(installed, "kept", {}))
        self.bound = True
        bound = getattr(self.runner, "bound", None)
        if installed and bound is not None:
            self.runner = bound(installed)

    def require_secrecy(self) -> None:
        """Held-out files are secret only when the worker and the checks run in containers."""
        held = sorted(self.held_out)
        if not held or sealed(self.runner, self.worker):
            return
        names = ", ".join(held)
        if not self.scripted:
            raise ControllerError(
                f"run {self.run_id} has held-out check {names}, which is secret only when the "
                f"worker and the checks both run in containers; use {relay_command('run')}"
            )
        print(
            f"run {self.run_id}: held-out check {names} is not secret under the local runner",
            file=sys.stderr,
        )

    def source_problems(self) -> list[str]:
        """Landing paths the source tree already has; the tree is not listed without held-out files."""
        if not self.held_out:
            return []
        return source_conflicts(self.held_out, self.workspace.paths(self.record.source_commit))

    def _move_run(
        self,
        target: RunState,
        rationale: str,
        evidence: tuple[str, ...] = (),
        **changes: object,
    ) -> RunRecord:
        self.record = self.records.advance(
            self.record.model_copy(update=changes) if changes else self.record,
            target,
            actor=CONTROLLER,
            at=self.clock(),
            rationale=rationale,
            evidence=evidence,
        )
        self._summarise(rebuild=True, rationale=rationale)
        return self.record

    def _move[R: (TaskRecord, AttemptRecord)](
        self,
        record: R,
        target: TaskState | AttemptState,
        rationale: str,
        actor: Actor = CONTROLLER,
        evidence: tuple[str, ...] = (),
        **changes: object,
    ) -> R:
        now = self.clock()
        if isinstance(record, TaskRecord) and target not in HELD and record.lease is not None:
            changes["lease"] = let_go(record.lease, now)
        changed = record.model_copy(update=changes) if changes else record
        moved = self.records.advance(
            changed, target, actor=actor, at=now, rationale=rationale, evidence=evidence
        )
        if isinstance(moved, TaskRecord):
            self.tally.moved_task(moved)
            self._summarise()
        else:
            self._learn(moved)
        return moved

    def _propose_note(self, record: TaskRecord, cause: str) -> None:
        """Propose `cause`, which only the controller words, as a note for later handoffs."""
        propose_note(
            self.notes,
            self.manifest.source.repository,
            f"Task {record.task_id} {cause}",
            OriginKind.RUN,
            self.run_id,
            self._say,
            proposal_id(self.run_id, record.task_id),
        )

    def _rejected_by(self, record: TaskRecord) -> str:
        """What the checks of the task's last attempt said, in the ids of the checks alone."""
        attempts = self.records.attempts(self.run_id, record.task_id)
        failed = sorted(
            {
                item.check_id
                for item in (attempts[-1].checks if attempts else ())
                if item.outcome is CheckOutcome.FAILED
            }
        )
        return (
            f"ran out of attempts; checks that failed: {', '.join(failed)}"
            if failed
            else ("ran out of attempts")
        )

    def _learn(self, attempt: AttemptRecord) -> None:
        """Take an attempt's settled cost from the evidence store once it has left the worker."""
        self.tally.moved_attempt(attempt)
        if attempt.state in (AttemptState.CLAIMED, AttemptState.RUNNING) or self.tally.knows(
            attempt
        ):
            return
        try:
            self.tally.ended(attempt)
        except Exception as error:
            self._say(f"the evidence of {attempt.attempt_id} was not read ({type(error).__name__})")
        if self.tally.knows(attempt):
            self._summarise()

    def _summarise(self, rebuild: bool = False, rationale: str | None = None) -> None:
        """Save the run's summary. A failure is printed with its type only; the next save repairs it."""
        try:
            problem = self.tally.rebuild(rationale) if rebuild or not self.tally.started else None
            if problem:
                self._say(f"the evidence was not read ({problem}); the summary keeps its spend")
            self.records.save_summary(self.tally.summary())
        except Exception as error:
            self._say(f"the summary was not saved ({type(error).__name__})")

    def _holds(self, now: datetime) -> Held:
        """The spans this run was held, its own pauses and the store's. Without control records
        nothing holds it and nothing is read."""
        if self.wishes.control is None:
            return NOT_HELD
        held = hold_spans(self.records, self.run_id, read_store(self.wishes.control), now)
        if held.damaged:
            self.wishes.tell_store()
        return held

    def _past_deadline(self) -> bool:
        now = self.clock()
        return past_deadline(
            self.record,
            self.manifest.execution.deadline_hours,
            self.records.questions(self.run_id),
            now,
            self._holds(now),
        )

    def _cut(self) -> bool:
        """Whether the host has cut the worker's attempts off to stop."""
        return isinstance(self.worker, HostStop) and self.worker.host_stopped()

    def _hold_for_cut(self, record: TaskRecord) -> None:
        """Send a task whose attempt the host cut off back to ready, with nothing counted and no
        backoff before it starts again."""
        self._move(record, TaskState.READY, f"waiting: {HOST_STOPPED}", blocker=HOST_STOPPED)

    def _say(self, message: str) -> None:
        print(f"run {self.run_id}: {message}", file=sys.stderr)

    def _plans(self) -> dict[str, SplitPlan]:
        return plans_of(self.manifest, self.records, self.run_id)

    def _every_task(self) -> tuple[Task, ...]:
        """The manifest's tasks and the sub-tasks of every plan accepted so far."""
        return every_task(self.manifest, self._plans())

    def _task(self, task_id: str) -> Task:
        return next(task for task in self._every_task() if task.id == task_id)

    def _added(self) -> dict[str, CheckDefinition]:
        """The checks the accepted plans add."""
        return added_of(self.manifest, self.acceptance, self._plans())

    def _checks(self, check_ids: Iterable[str]) -> list[CheckDefinition]:
        """Approved checks, or ones an accepted plan added, read from the store once."""
        added = self._added()
        return [added[each] if each in added else self.acceptance.check(each) for each in check_ids]

    def _tasks(self) -> dict[str, TaskRecord]:
        stored = {record.task_id: record for record in self.records.tasks(self.run_id)}
        return {task.id: stored[task.id] for task in self._every_task()}

    def _candidate(self) -> CandidateRecord:
        candidate = self.records.candidate(self.run_id)
        if candidate is None:
            raise ControllerError(f"run {self.run_id} has no candidate record")
        return candidate

    def _prepare(self) -> None:
        stored = {record.task_id for record in self.records.tasks(self.run_id)}
        for task in self.manifest.tasks:
            if task.id not in stored:
                self.records.create(
                    TaskRecord(
                        schema_version="1.0",
                        run_id=self.run_id,
                        task_id=task.id,
                        input_revision=self.revision,
                        state=TaskState.PENDING,
                        version=0,
                        updated_at=self.clock(),
                    )
                )
        source = self.record.source_commit
        if self.records.candidate(self.run_id) is None:
            self.records.save_candidate(
                CandidateRecord(
                    schema_version="1.0", run_id=self.run_id, base_commit=source, head=source
                )
            )
        self._point_branch(self._candidate().head)
        self._summarise(rebuild=True)

    def _point_branch(self, head: str) -> None:
        """The candidate record is the authority; the branch follows it."""
        name = run_branch(self.run_id)
        current = self.workspace.ref(name)
        if current != head and not self.workspace.set_ref(name, head, current):
            raise ControllerError(f"{name} moved while the controller was updating it")

    def _merged(self, task_id: str, candidate: str) -> Merged | None:
        onto = self._candidate().head
        head = self.workspace.merge(onto, candidate, f"relay: integrate {task_id}")
        return None if head is None else Merged(head, onto)

    def _integrate(self, attempt: AttemptRecord, candidate: str, merged: Merged) -> None:
        self._integrate_step(attempt.task_id, attempt.attempt_id, candidate, merged)

    def _integrate_step(
        self, task_id: str, attempt_id: str, candidate: str, merged: Merged
    ) -> None:
        current = self._candidate()
        if current.head != merged.onto:
            raise ControllerError(
                f"the run branch moved from {merged.onto} to {current.head} during a merge"
            )
        step = Integration(
            task_id=task_id,
            attempt_id=attempt_id,
            candidate_commit=candidate,
            head=merged.head,
        )
        update = {
            "head": merged.head,
            "integrated": (*current.integrated, step),
            "base_cuts": 0,
            "disk_holds": 0,
            "short_holds": 0,
            "cut_question": None,
        }
        self.records.save_candidate(current.model_copy(update=update))
        self._point_branch(merged.head)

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

    def _block(self, record: TaskRecord, detail: str) -> None:
        record = record.model_copy(update={"disk_holds": 0, "short_holds": 0})
        self._move(record, TaskState.BLOCKED, detail, blocker=detail)

    def _reject(
        self,
        attempt: AttemptRecord,
        category: FailureCategory,
        detail: str,
        verdict: Verdict | None = None,
    ) -> AttemptRecord:
        if verdict is not None:
            self._keep_logs(attempt, verdict.checks)
        return self._move(
            attempt,
            AttemptState.REJECTED,
            detail,
            VERIFIER,
            failure_category=category,
            detail=detail,
            checks=verdict.checks if verdict else (),
            bundle=keep_attempt_bundle(
                self.workspace, self.bundles, self.run_id, attempt, self.record.source_commit
            ),
        )

    def _keep_logs(self, attempt: AttemptRecord, checks: tuple[CheckRecord, ...]) -> None:
        keep_check_logs(
            self.bundles,
            self.run_id,
            attempt.attempt_id,
            checks,
            self.directory,
            unlogged(self.acceptance.checks),
        )

    def _limit(self, record: TaskRecord) -> int:
        """The semantic attempts the task may use on its rung."""
        found = self.manifest.execution.escalation
        if record.rung and found is not None:
            return found.max_attempts
        return self.manifest.execution.max_semantic_attempts_per_task

    def _escalation(self, record: TaskRecord) -> Escalation | None:
        """The escalation block when the run is within its deadline and the task is on rung 0 on a
        code tier cheaper than the one to move to."""
        found = self.manifest.execution.escalation
        if found is None or record.rung != 0 or self._past_deadline():
            return None
        return found if can_escalate(self._task(record.task_id).route_policy, found.to) else None

    def _pool_short(self, found: Escalation) -> str | None:
        """Why the escalation pool cannot pay for one more escalated task, or None when it can.

        Each task with a rung 1 attempt, or on rung 1, commits a whole escalated budget while it
        is not finished, and the smaller of that budget and what its rung 1 attempts used once it
        is. A cost that cannot be read leaves no room.
        """
        pool = self.manifest.budget.escalation_model_usd
        if self.tally.problem is not None:
            return POOL_UNREADABLE
        if pool is None:
            return POOL_SPENT
        budget = to_nanos(found.task_budget_usd)
        escalated = []
        for task in self._every_task():
            held = [a for a in self.records.attempts(self.run_id, task.id) if a.rung > 0]
            state = self.tally.tasks[task.id].state
            if not held and self.tally.tasks[task.id].rung == 0:
                continue
            spent = [self.tally.spent(attempt) for attempt in held] if state in FINISHED else []
            known = (
                None if any(each is None for each in spent) else sum(each or 0 for each in spent)
            )
            escalated.append(EscalatedTask(state in FINISHED, known))
        standing = pool_standing(to_nanos(pool), budget, escalated)
        if standing.committed_nanos is None:
            return POOL_UNREADABLE
        return None if standing.can_escalate else POOL_SPENT

    def _route_policy(self, record: TaskRecord, task: Task) -> str:
        found = self.manifest.execution.escalation
        return found.to if record.rung and found is not None else task.route_policy

    def _escalate(self, record: TaskRecord, found: Escalation, why: str) -> None:
        """Send the task back to ready on rung 1, with its semantic attempts counted afresh."""
        self._move(
            record,
            TaskState.READY,
            f"escalating to {found.to}: {why}",
            rung=1,
            semantic_attempts=0,
        )

    def _retry_semantic(self, record: TaskRecord, detail: str) -> None:
        used = record.semantic_attempts + 1
        if used < self._limit(record):
            self._move(record, TaskState.READY, f"retrying: {detail}", semantic_attempts=used)
            return
        found = self._escalation(record)
        short = None if found is None else self._pool_short(found)
        if found is not None and short is None:
            self._escalate(
                record, found, f"attempt {used} of {used} allowed was turned down: {detail}"
            )
            return
        why = f"; {short}" if short else ""
        reason = (
            f"attempt {used} of {used} allowed was turned down{self._ran(record)}{why}: {detail}"
        )
        self._give_up(record, reason, cause=self._rejected_by(record), semantic_attempts=used)

    def _out_of_budget(self, record: TaskRecord, attempt: AttemptRecord, detail: str) -> None:
        """Escalate the task when its own budget is spent and a dearer tier can be paid for, else
        fail it for good: the budget its later attempts would draw on is spent.

        The budget is the task's own when the gateway named this task's scope or this attempt's,
        read from the attempt's evidence. It escalates only if every rung 0 attempt of the task
        has a final record that holds nothing, so the budget went on settled spend. An attempt
        with no readable final record, or any amount held, means part of the budget may be held
        for an attempt that was cut off, which no model spend used: the task fails instead.
        """
        record = record.model_copy(update={"disk_holds": 0, "short_holds": 0, "base_cuts": 0})
        scope = self.tally.refusal_scope(attempt)
        budget = budget_words(scope) or "the model budget"
        own = scope in (
            task_scope(self.run_id, record.task_id),
            attempt_scope(self.run_id, record.task_id, attempt.attempt_id),
        )
        settled = own and self._settled_only(record)
        found = self._escalation(record) if settled else None
        short = None if found is None else self._pool_short(found)
        if found is not None and short is None:
            self._escalate(record, found, f"{budget} is spent: {detail}")
            return
        why = f"; {short}" if short else ""
        if own and not settled:
            why = f"; {HELD_FOR_CUT_OFF}"
        if scope is None:
            why = f"; {REFUSAL_UNREAD}"
        reason = f"{budget} is spent, so no attempt can follow{self._ran(record)}{why}: {detail}"
        self._give_up(record, reason, own, semantic_attempts=record.semantic_attempts + 1)

    def _give_up(
        self,
        record: TaskRecord,
        reason: str,
        splittable: bool = True,
        *,
        cause: str | None = None,
        **changes: Any,
    ) -> None:
        """Fail the task, unless it may be split into smaller ones first. A budget that is not the
        task's own is not made larger by splitting the task. A `cause` is proposed as a note once
        the task has failed."""
        if not (splittable and self._split(record, reason, **changes)):
            self._move(record, TaskState.FAILED, reason, blocker=reason, **changes)
            if cause is not None:
                self._propose_note(record, cause)

    def _split(self, record: TaskRecord, reason: str, **changes: Any) -> bool:
        """Split the task into planned sub-tasks and say so; False when it cannot be."""
        return False

    def _settled_only(self, record: TaskRecord) -> bool:
        """Whether every rung 0 attempt of the task has a final record holding no funds."""
        attempts = self.records.attempts(self.run_id, record.task_id)
        return all(self.tally.held(a) == 0 for a in attempts if a.rung == 0)

    def _ran(self, record: TaskRecord) -> str:
        """How many attempts of the task ran, on each rung once it escalated, and how many of
        those asked the owner."""
        attempts = self.records.attempts(self.run_id, record.task_id)
        asked = sum(feedback.asked(attempt) for attempt in attempts)
        noun = "attempt" if len(attempts) == 1 else "attempts"
        rungs = Counter(attempt.rung for attempt in attempts)
        split = both_models(rungs[0], rungs[1]) if rungs[1] else ""
        said = f", {asked} asked the owner" if asked else ""
        return f" ({len(attempts)} {noun} ran{split}{said})"

    def _retry_infrastructure(self, record: TaskRecord, detail: str) -> None:
        used = record.infrastructure_retries + 1
        if used > self.manifest.execution.max_infrastructure_retries:
            reason = f"infrastructure retries ran out: {detail}"
            self._move(
                record, TaskState.FAILED, reason, infrastructure_retries=used, blocker=reason
            )
        else:
            self._move(record, TaskState.READY, f"retrying: {detail}", infrastructure_retries=used)

    def _ran_out(self, attempt: AttemptRecord, detail: str) -> str:
        """`detail` followed, for a candidate kept beside a spent budget, by the limit that ran
        out, read from the attempt's evidence."""
        limit = self.tally.refusal_limit_usd(attempt) if spent(attempt) else None
        if limit is None:
            return detail
        budget = budget_words(self.tally.refusal_scope(attempt)) or "a budget"
        return f"{detail}; the model budget ran out: {budget} has a limit of {limit} USD"

    def _turn_down(self, record: TaskRecord, attempt: AttemptRecord, error: GitError) -> None:
        record = record.model_copy(update={"disk_holds": 0, "short_holds": 0, "base_cuts": 0})
        detail = self._ran_out(attempt, bad_change(error))
        self._reject(attempt, FailureCategory.SEMANTIC, detail)
        self._retry_or_stop(record, attempt, detail)

    def _retry_or_stop(self, record: TaskRecord, attempt: AttemptRecord, detail: str) -> None:
        """Turn down an attempt whose candidate was not accepted: a spent budget ends the task as
        it does for a result with no candidate, anything else counts as a failed attempt."""
        if spent(attempt):
            self._out_of_budget(record, attempt, detail)
        else:
            self._retry_semantic(record, detail)

    def _accept_task(self, record: TaskRecord, candidate: str) -> None:
        record = record.model_copy(update={"disk_holds": 0, "short_holds": 0})
        if record.state is TaskState.RUNNING:
            record = self._move(record, TaskState.VERIFYING, "a candidate was produced")
        kept = keep_bundle(
            self.workspace,
            self.bundles,
            self.run_id,
            record.task_id,
            candidate,
            self.record.source_commit,
        )
        self._move(
            record,
            TaskState.ACCEPTED,
            "its attempt was accepted",
            VERIFIER,
            accepted_commit=candidate,
            bundle=kept,
        )
