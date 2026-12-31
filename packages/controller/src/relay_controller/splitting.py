"""Splitting a code task that is too big for one attempt into the sub-tasks of a plan."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from relay_controller import feedback
from relay_controller.crashes import (
    DISK_FULL_ATTEMPT,
    DISK_SHORT_ATTEMPT,
    crash_detail,
    too_often_full,
    too_often_short,
)
from relay_controller.environments import note_of
from relay_controller.notices import Notice
from relay_controller.questioning import Questioning
from relay_controller.questions import STOP_NOTE, controller_question
from relay_controller.sentences import STOPPED_OPEN, STOPPED_PLANNING
from relay_controller.session import HOLDER
from relay_controller.worker import Assignment, AttemptHeldError, Planner
from relay_domain.acceptance import CheckAdapter
from relay_domain.catalog import load_catalog
from relay_domain.funding import first_request_nanos
from relay_domain.leases import claim
from relay_domain.lemmas import inherited
from relay_domain.manifest import Task
from relay_domain.money import from_nanos
from relay_domain.questions import RUN_AS_WRITTEN, RUN_PLAN, STOP, QuestionKind
from relay_domain.splitting import (
    SplitPlan,
    budget_problem,
    lemma_derivations,
    split_problems,
    sub_tasks,
)
from relay_domain.states import AttemptState, FailureCategory, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.plans import accepted_plan
from relay_store.reading import resumable_tasks

PLAN_FAILED = "the plan could not be made"


class Splitting(Questioning):
    held_plan = False

    def _split(self, record: TaskRecord, reason: str, **changes: Any) -> bool:
        """Plan the task's split, once, when it may split and has no accepted commit.

        The planning attempt is the task's next attempt and draws on its budget.
        """
        task = self._task(record.task_id)
        attempts = self.records.attempts(self.run_id, task.id)
        if not self._can_split(record, task, attempts) or self._past_deadline():
            return False
        changes["attempts"] = record.attempts + 1
        record = self._move(
            record, TaskState.SPLITTING, f"too big for one attempt: {reason}", **changes
        )
        self._plan(record, task, reason)
        return True

    def _can_split(
        self, record: TaskRecord, task: Task, attempts: tuple[AttemptRecord, ...]
    ) -> bool:
        """Whether the task may still be split: it may, has no accepted commit and no plan yet,
        and the worker can plan."""
        return (
            task.may_split
            and record.accepted_commit is None
            and isinstance(self.worker, Planner)
            and not any(attempt.plan is not None for attempt in attempts)
        )

    def _split_by(self, from_run: str, plan: SplitPlan) -> None:
        """Split the task by a plan an earlier run accepted, leaving the same records a planning
        attempt of this run would have. Each step is skipped when it is already done, so a
        stopped controller goes on from where it was."""
        task = self._task(plan.parent)
        attempt_id = f"{task.id}-1"
        self._create_sub_tasks(task, plan)
        record = next(item for item in self.records.tasks(self.run_id) if item.task_id == task.id)
        attempt = next(
            (
                item
                for item in self.records.attempts(self.run_id, task.id)
                if item.attempt_id == attempt_id
            ),
            None,
        )
        if attempt is None:
            now = self.clock()
            lease = claim(
                record.lease,
                HOLDER,
                now,
                timedelta(hours=self.manifest.execution.max_attempt_hours),
            )
            attempt = AttemptRecord(
                schema_version="1.0",
                run_id=self.run_id,
                task_id=task.id,
                attempt_id=attempt_id,
                number=1,
                input_revision=self.revision,
                state=AttemptState.CLAIMED,
                version=0,
                holder=HOLDER,
                fencing_token=lease.fencing_token,
                base_commit=self.record.source_commit,
                route_policy=self._route_policy(record, task),
                rung=record.rung,
                updated_at=now,
            )
            self.records.create(attempt)
        note = f"the plan of run {from_run}"
        steps = (
            AttemptState.CLAIMED,
            AttemptState.RUNNING,
            AttemptState.SUBMITTED,
            AttemptState.ACCEPTED,
        )
        for state in steps[steps.index(attempt.state) + 1 :]:
            attempt = self._move(attempt, state, note, plan=plan)
        if record.state is TaskState.PENDING:
            self._move(
                record,
                TaskState.SPLITTING,
                f"split by the plan of run {from_run}, which the owner approved with the carry",
                attempts=1,
                allowed_plan=attempt_id,
            )

    def _plan(self, record: TaskRecord, task: Task, reason: str) -> None:
        now = self.clock()
        earlier = self.records.attempts(self.run_id, task.id)
        number = max((attempt.number for attempt in earlier), default=0) + 1
        lease = claim(
            record.lease, HOLDER, now, timedelta(hours=self.manifest.execution.max_attempt_hours)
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
            base_commit=self.record.source_commit,
            route_policy=self._route_policy(record, task),
            rung=record.rung,
            updated_at=now,
        )
        self.records.create(attempt)
        attempt = self._move(attempt, AttemptState.RUNNING, "the planning attempt started")
        earlier = self.records.attempts(self.run_id, task.id)
        base = self._base(task) or self.record.source_commit
        tree = self.workspace.checkout(base, attempt.attempt_id)
        assignment = Assignment(
            run_id=self.run_id,
            task=task,
            attempt_id=attempt.attempt_id,
            number=number,
            route_policy=self._route_policy(record, task),
            rung=attempt.rung,
            base_commit=base,
            tree=tree,
            brief=self.brief,
            feedback=feedback.history(earlier),
            notes=feedback.notes(earlier),
            answers=self._answers(task.id),
            environment_note=note_of(task.environment, self.installed.get(task.environment)),
            dependencies=self.installed,
        )
        planner = self.worker
        assert isinstance(planner, Planner)
        try:
            plan = planner.plan(assignment)
        except AttemptHeldError as error:
            self._move(
                attempt,
                AttemptState.CANCELLED,
                str(error),
                failure_category=FailureCategory.INFRASTRUCTURE,
                detail=str(error),
            )
            if stopped := self._plans_held(task.id):
                self._block(record, stopped)
                return
            self.held_plan = True
            return
        except Exception as error:
            detail = crash_detail(error)
            self._move(
                attempt,
                AttemptState.CRASHED,
                detail,
                failure_category=FailureCategory.INFRASTRUCTURE,
                detail=detail,
            )
            self._fail_split(record, f"{PLAN_FAILED}: {detail}", reason)
            return
        finally:
            self.workspace.remove(tree)
        attempt = self._move(attempt, AttemptState.SUBMITTED, "the plan arrived", plan=plan)
        self._judge_plan(record, task, attempt, plan)

    def _plans_held(self, task_id: str) -> str:
        """Why the task stops for the owner after its latest planning attempts were held for a
        short disk, or nothing while it may be planned again. An attempt held for another reason
        neither counts nor ends the row."""
        full = short = 0
        for attempt in reversed(self.records.attempts(self.run_id, task_id)):
            if (
                attempt.state is not AttemptState.CANCELLED
                or attempt.failure_category is not FailureCategory.INFRASTRUCTURE
            ):
                break
            full += attempt.detail == DISK_FULL_ATTEMPT
            short += attempt.detail == DISK_SHORT_ATTEMPT
        return too_often_full(full) or too_often_short(short)

    def _judge_plan(
        self,
        record: TaskRecord,
        task: Task,
        attempt: AttemptRecord,
        plan: SplitPlan,
        approved: bool = False,
    ) -> None:
        """Run the plan if it stays inside the task, put it to the owner if only the owner can
        allow it, and turn it down when it cannot run at all."""
        left = self._left(task)
        taken = {each.id for each in self._every_task()}
        checks = set(self._added())
        hard = split_problems(task, plan, self.acceptance, taken, checks, owner_approves=True)
        if left is None:
            hard.append("what the task's attempts spent could not be read")
        else:
            least = first_request_nanos(str(task.route_policy), load_catalog())
            if found := budget_problem(left, plan, least):
                hard.append(found)
        asking = (
            [] if hard or approved else split_problems(task, plan, self.acceptance, taken, checks)
        )
        if hard:
            detail = "the plan to split it was not run: " + "; ".join(hard)
            self._reject(attempt, FailureCategory.SEMANTIC, detail)
            self._ask_plan(record, attempt, plan, detail, False)
        elif asking:
            detail = "the plan to split it needs the owner: " + "; ".join(asking)
            self._ask_plan(record, attempt, plan, detail, True)
        else:
            assert left is not None
            self._run_plan(task, attempt, plan.model_copy(update={"budget_usd": left}))

    def _ask_plan(
        self, record: TaskRecord, attempt: AttemptRecord, plan: SplitPlan, detail: str, ok: bool
    ) -> None:
        """Block the task with a question that shows the plan, and the answer that runs it when
        the owner may allow it."""
        held = self._held(record.task_id)
        if not any(question.pending for question in held):
            listed = "\n".join(f"- {plan.task_id(sub)}: {sub.goal}" for sub in plan.tasks)
            body = f"Task {record.task_id} is too big for one attempt. {detail[:1].upper()}{detail[1:]}.\n\n{plan.summary}\n{listed}"
            choices = (RUN_PLAN, RUN_AS_WRITTEN, STOP) if ok else (RUN_AS_WRITTEN, STOP)
            self._ask(
                [
                    controller_question(
                        record.task_id,
                        attempt.number,
                        record.run_id,
                        held,
                        body,
                        QuestionKind.OTHER,
                        choices,
                        self.clock(),
                        attempt_id=attempt.attempt_id,
                        tail=STOP_NOTE,
                    )
                ]
            )
        self._move(record, TaskState.BLOCKED, detail, blocker=detail, allowed_plan=None)

    def _run_plan(self, task: Task, attempt: AttemptRecord, plan: SplitPlan) -> None:
        self._create_sub_tasks(task, plan)
        self._move(attempt, AttemptState.ACCEPTED, "the plan stays inside the task", plan=plan)
        names = ", ".join(plan.task_id(sub) for sub in plan.tasks)
        notice = f"task {task.id} was split into {names}: {plan.summary}"
        self._say(notice)
        self.notifier.notify(Notice(self.run_id, task.id, notice, 1, self.clock()))

    def _hold_lemmas(self) -> None:
        """Lay the trusted statement of each accepted lemma where its statement check looks for
        it: the plan's own text, and the copies the split task's check already holds."""
        tasks = {task.id: task for task in self.manifest.tasks}
        for task_id, plan in self._plans().items():
            checks = [self.acceptance.check(each) for each in tasks[task_id].acceptance_checks]
            base = inherited(checks)
            derived, _ = lemma_derivations(plan, checks)
            for sub in plan.tasks:
                item = derived.get(sub.id)
                if item is None or base is None:
                    continue
                statement = next(c for c in item.checks if c.adapter is CheckAdapter.LEAN_CHALLENGE)
                if statement.id in self.held_out:
                    continue
                files: dict[str, Path] = {}
                for landing, data in item.files.items():
                    path = self.directory / "lemmas" / plan.task_id(sub) / landing
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                    files[landing] = path
                parent_files = self.held_out.get(base.challenge.id, {})
                files |= {
                    landing: parent_files[landing]
                    for landing in item.inherited_landings
                    if landing in parent_files
                }
                self.held_out = {**self.held_out, statement.id: files}

    def _left(self, task: Task) -> Decimal | None:
        """What the task's own budget has left after the attempts it made on its own rung, settled
        and held funds together; escalated attempts draw on the pool. None when an attempt's cost
        cannot be read."""
        spent = 0
        for attempt in self.records.attempts(self.run_id, task.id):
            if attempt.rung:
                continue
            used = self.tally.spent(attempt)
            if used is None:
                return None
            spent += used
        return max(task.model_budget_usd - from_nanos(spent), Decimal(0))

    def _create_sub_tasks(self, task: Task, plan: SplitPlan) -> None:
        stored = {item.task_id for item in self.records.tasks(self.run_id)}
        for sub in sub_tasks(task, plan):
            if sub.id not in stored:
                record = TaskRecord(
                    schema_version="1.0",
                    run_id=self.run_id,
                    task_id=sub.id,
                    input_revision=self.revision,
                    state=TaskState.PENDING,
                    version=0,
                    updated_at=self.clock(),
                )
                self.records.create(record)
                self.tally.moved_task(record)

    def _plan_allowed(self, attempt: AttemptRecord) -> bool:
        return any(
            question.attempt_id == attempt.attempt_id and question.answer == RUN_PLAN
            for question in self._held(attempt.task_id)
        )

    def _resume_tasks(self) -> None:
        """Run the plan of a task whose owner allowed it, and turn down the plan of one whose
        owner did not, before the tasks go on."""
        _, resumable, _ = resumable_tasks(self.records, self.run_id)
        for task_id in resumable:
            attempts = self.records.attempts(self.run_id, task_id)
            last = attempts[-1] if attempts else None
            if last is None or last.plan is None or last.state is not AttemptState.SUBMITTED:
                continue
            if self._plan_allowed(last):
                self.tally.asked()
                record = self._move(
                    self._tasks()[task_id],
                    TaskState.SPLITTING,
                    "the owner allowed the plan",
                    allowed_plan=last.attempt_id,
                )
                self._judge_plan(record, self._task(task_id), last, last.plan, approved=True)
            else:
                self._reject(last, FailureCategory.SEMANTIC, "the owner did not allow the plan")
        super()._resume_tasks()

    def _fail_split(self, record: TaskRecord, why: str, reason: str) -> None:
        text = f"{why}; the task gave up first: {reason}"
        self._move(record, TaskState.FAILED, text, blocker=text)

    def _resume_split(self, record: TaskRecord) -> None:
        """Take a task a stopped controller left splitting to the step it had reached.

        A task whose last attempt holds no accepted or submitted plan fails: the controller
        stopped before, during or after a planning attempt that came to nothing.
        """
        task = self._task(record.task_id)
        attempts = self.records.attempts(self.run_id, task.id)
        last = attempts[-1] if attempts else None
        if last is not None and last.plan is not None:
            if last.state is AttemptState.SUBMITTED:
                self._judge_plan(record, task, last, last.plan, self._plan_allowed(last))
            elif last.state is AttemptState.REJECTED:
                plan = last.plan
                self._ask_plan(record, last, plan, last.detail, False)
            return
        if (
            last is not None
            and last.state is AttemptState.CANCELLED
            and last.failure_category is FailureCategory.INFRASTRUCTURE
        ):
            if stopped := self._plans_held(task.id):
                self._block(record, stopped)
            else:
                self._plan(record, task, "the planning attempt was held")
            return
        if last is not None and last.state in (AttemptState.CLAIMED, AttemptState.RUNNING):
            self._move(
                last,
                AttemptState.CRASHED,
                STOPPED_OPEN,
                failure_category=FailureCategory.INFRASTRUCTURE,
                detail=STOPPED_OPEN,
            )
        self._fail_split(record, PLAN_FAILED, STOPPED_PLANNING)

    def _settle_splits(self) -> None:
        """Accept a split task whose final sub-task was accepted, and fail one that cannot be
        finished because a sub-task failed or was cancelled, cancelling the sub-tasks still to run."""
        tasks = self._tasks()
        for task in self.manifest.tasks:
            parent = tasks[task.id]
            plan = accepted_plan(self.records.attempts(self.run_id, task.id))
            if plan is None or parent.state is not TaskState.SPLITTING:
                continue
            subs = [tasks[plan.task_id(sub)] for sub in plan.tasks]
            join = subs[-1]
            if join.state is TaskState.ACCEPTED and join.accepted_commit is not None:
                self._move(
                    parent,
                    TaskState.ACCEPTED,
                    f"its final sub-task {join.task_id} was accepted",
                    accepted_commit=join.accepted_commit,
                    bundle=join.bundle,
                    joined_by=join.task_id,
                )
                continue
            lost = next(
                (sub for sub in subs if sub.state in (TaskState.FAILED, TaskState.CANCELLED)), None
            )
            if lost is None:
                continue
            for sub in subs:
                if sub.state in (TaskState.PENDING, TaskState.READY):
                    self._move(sub, TaskState.CANCELLED, f"{lost.task_id} did not finish")
            why = f"sub-task {lost.task_id} did not finish: {lost.blocker or lost.state.value}"
            self._move(parent, TaskState.FAILED, why, blocker=why)
