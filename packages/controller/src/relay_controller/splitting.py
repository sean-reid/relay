"""Splitting a code task that is too big for one attempt into the sub-tasks of a plan."""

from datetime import timedelta
from typing import Any

from relay_controller import feedback
from relay_controller.crashes import crash_detail
from relay_controller.environments import note_of
from relay_controller.notices import Notice
from relay_controller.questioning import Questioning
from relay_controller.session import HOLDER
from relay_controller.split_tasks import accepted_plan
from relay_controller.worker import Assignment, Planner
from relay_domain.leases import claim
from relay_domain.manifest import Task
from relay_domain.splitting import SplitPlan, split_problems, sub_tasks
from relay_domain.states import AttemptState, FailureCategory, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord

PLAN_FAILED = "the plan could not be made"


class Splitting(Questioning):
    def _split(self, record: TaskRecord, reason: str, spent: bool, **changes: Any) -> bool:
        """Plan the task's split, once, when it may split and has no accepted commit.

        The planning attempt is the task's next attempt and draws on its budget. A task that gave
        up because that budget is spent plans on the escalated tier when the pool can pay for it.
        """
        task = self._task(record.task_id)
        attempts = self.records.attempts(self.run_id, task.id)
        if (
            not task.may_split
            or record.accepted_commit is not None
            or not isinstance(self.worker, Planner)
            or any(attempt.plan is not None for attempt in attempts)
            or self._past_deadline()
        ):
            return False
        found = self._escalation(record) if spent else None
        if found is not None and self._pool_short(found) is None:
            changes["rung"] = 1
        changes["attempts"] = record.attempts + 1
        record = self._move(
            record, TaskState.SPLITTING, f"too big for one attempt: {reason}", **changes
        )
        self._plan(record, task, reason)
        return True

    def _plan(self, record: TaskRecord, task: Task, reason: str) -> None:
        now = self.clock()
        number = record.attempts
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
        self._judge_plan(record, task, attempt, plan, reason)

    def _judge_plan(
        self, record: TaskRecord, task: Task, attempt: AttemptRecord, plan: SplitPlan, reason: str
    ) -> None:
        taken = {each.id for each in self._every_task()}
        problems = split_problems(task, plan, self.acceptance, taken)
        if problems:
            detail = "the plan to split it was not run: " + "; ".join(problems)
            self._reject(attempt, FailureCategory.SEMANTIC, detail)
            self._block(record, f"{detail}. Trying again runs the task as written.")
            return
        self._create_sub_tasks(task, plan)
        self._move(attempt, AttemptState.ACCEPTED, "the plan stays inside the task", plan=plan)
        names = ", ".join(plan.task_id(sub) for sub in plan.tasks)
        notice = f"task {task.id} was split into {names}: {plan.summary}"
        self._say(notice)
        self.notifier.notify(Notice(self.run_id, task.id, notice, 1, self.clock()))

    def _create_sub_tasks(self, task: Task, plan: SplitPlan) -> None:
        stored = {item.task_id for item in self.records.tasks(self.run_id)}
        for sub in sub_tasks(task, plan):
            if sub.id not in stored:
                self.records.create(
                    TaskRecord(
                        schema_version="1.0",
                        run_id=self.run_id,
                        task_id=sub.id,
                        input_revision=self.revision,
                        state=TaskState.PENDING,
                        version=0,
                        updated_at=self.clock(),
                    )
                )

    def _fail_split(self, record: TaskRecord, why: str, reason: str) -> None:
        text = f"{why}; the task gave up first: {reason}"
        self._move(record, TaskState.FAILED, text, blocker=text)

    def _resume_split(self, record: TaskRecord) -> None:
        """Take a task a stopped controller left splitting to the step it had reached."""
        task = self._task(record.task_id)
        attempts = self.records.attempts(self.run_id, task.id)
        last = attempts[-1] if attempts else None
        if last is None or last.plan is None or last.state is AttemptState.ACCEPTED:
            if (
                last is not None
                and last.plan is None
                and last.state
                in (
                    AttemptState.CLAIMED,
                    AttemptState.RUNNING,
                )
            ):
                self._move(
                    last,
                    AttemptState.CRASHED,
                    "the controller stopped while this attempt was open",
                    failure_category=FailureCategory.INFRASTRUCTURE,
                    detail="the controller stopped while this attempt was open",
                )
                self._fail_split(record, PLAN_FAILED, "the controller stopped while planning")
            return
        if last.state is AttemptState.SUBMITTED:
            self._judge_plan(record, task, last, last.plan, "")
        elif last.state is AttemptState.REJECTED and not record.blocker:
            self._block(record, last.detail)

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
