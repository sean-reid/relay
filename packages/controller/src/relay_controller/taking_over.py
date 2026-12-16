"""Accepting, at the start of a run, the tasks it carries from an earlier one."""

from relay_controller.bundling import keep_bundle, restore
from relay_controller.combine import Combining
from relay_controller.splitting import Splitting
from relay_controller.verify import scope_problems
from relay_domain.approval import RUN_APPROVAL_USD, over_line
from relay_domain.carry import CARRY_FILE, CarriedTask, CarryRecord, open_ceiling_usd
from relay_domain.loading import explain, load_json
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_domain.text import shown
from relay_store.carry import in_order, problems
from relay_store.gitio import GitError
from relay_store.plans import accepted_plan

REASON_MAX = 500


def _reason(text: str) -> str:
    """Why a task stays open, without control characters, cut to what a record holds."""
    clean = shown(text).strip() or "it could not be carried"
    return clean if len(clean) <= REASON_MAX else f"{clean[: REASON_MAX - 3]}..."


class TakingOver(Combining, Splitting):
    def _carried(self) -> CarryRecord | None:
        if all(entry.path != CARRY_FILE for entry in self.inputs.index(self.revision).files):
            return None
        path = self.inputs.input_file(self.revision, CARRY_FILE)
        return CarryRecord.model_validate(load_json(path.read_text("utf-8")))

    def _take_over(self) -> RunRecord | None:
        """Accept each carried task with the commit its earlier run kept, in dependency order.

        A task whose commit cannot be restored, whose paths the new run does not allow, or that no
        longer merges stays open, and so does every carried task that builds on it. When they
        raise the ceiling past the approval line the owner approved a lower one under, the first
        of them is blocked with a question, and the run waits for the answer. Returns the run when
        it failed or waits, and None when it goes on.
        """
        try:
            record = self._carried()
        except (ValueError, OSError) as error:
            return self._move_run(RunState.FAILED, f"{CARRY_FILE} cannot be read: {explain(error)}")
        if record is None:
            return None
        split = all(
            accepted_plan(self.records.attempts(self.run_id, each.parent)) is not None
            for each in record.splits
        )
        if split and all(
            self._tasks()[item.id].state is not TaskState.PENDING for item in record.every_carried()
        ):
            return None
        faults = problems(
            self.records, self.inputs, self.inputs.index(self.revision), self.manifest
        )
        if faults:
            return self._move_run(
                RunState.FAILED, f"the carried tasks do not match the store: {'; '.join(faults)}"
            )
        for each in record.splits:
            self._split_by(record.from_run, each.plan)
        carried = {item.id: item for item in record.every_carried()}
        left_open: set[str] = set()
        why_open: dict[str, str] = {}
        for task in in_order(self.manifest.model_copy(update={"tasks": self._every_task()})):
            item = carried.get(task.id)
            if item is None or self._tasks()[task.id].state is not TaskState.PENDING:
                continue
            blocking = next((name for name in task.depends_on if name in left_open), None)
            why = (
                f"its dependency {blocking} stays open"
                if blocking
                else self._admit(record.from_run, item)
            )
            if why is not None:
                why = _reason(why)
                left_open.add(task.id)
                why_open[task.id] = why
                self._say(f"task {task.id} is not carried from run {record.from_run}: {why}")
                self._record_reopened(task.id, record.from_run, why)
        return self._approved(record, [item.id for item in record.every_carried()], why_open)

    def _record_reopened(self, task_id: str, from_run: str, why: str) -> None:
        """Keep the first reason on the task record."""
        record = self._tasks()[task_id]
        if record.reopened is None:
            self._move(
                record,
                TaskState.PENDING,
                f"not carried from run {from_run}",
                reopened=why,
            )

    def _admit(self, from_run: str, item: CarriedTask) -> str | None:
        """Merge the carried commit into the run branch and accept the task, or say why not."""
        if (changed := self._dependencies_changed(item)) is not None:
            return changed
        commit = item.source.commit
        task = self._task(item.id)
        if not self.workspace.has_commit(commit) and not restore(
            self.workspace, self.bundles, from_run, item.bundle, commit
        ):
            return "its bundle could not be restored"
        integrated = {step.task_id for step in self._candidate().integrated}
        if item.id not in integrated:
            try:
                found = scope_problems(
                    self.workspace,
                    task,
                    item.source.base_commit,
                    commit,
                    self._run_definitions(),
                    self.held_out,
                )
                if found:
                    return "; ".join(found)
                merged = self._merged(item.id, commit)
            except GitError as error:
                return f"git could not process its commit: {error}"
            if merged is None:
                return f"its commit conflicts with the run branch at {self._candidate().head}"
            self._integrate_step(item.id, item.source.attempt_id, commit, merged)
        kept = keep_bundle(
            self.workspace, self.bundles, self.run_id, item.id, commit, self.record.source_commit
        )
        self._move(
            self._tasks()[item.id],
            TaskState.ACCEPTED,
            f"carried from attempt {item.source.attempt_id} of run {item.source.run_id}: "
            "its fingerprint is unchanged",
            accepted_commit=commit,
            bundle=kept,
            carried=item.source,
            reopened=None,
        )
        return None

    def _dependencies_changed(self, item: CarriedTask) -> str | None:
        """Why the installs the carried task was accepted under are not this run's, or None when
        each check that accepted it ran against the same dependencies."""
        if not self.bound:
            return "dependencies not checked"
        recorded = {check.check_id: check for check in item.source.checks}
        names = self._task(item.id).acceptance_checks
        for name, definition in zip(names, self._checks(names), strict=True):
            check = recorded.get(name)
            if check is None or check.dependency_digest is None:
                return "its dependencies were not recorded"
            environment = definition.environment
            if check.dependency_digest != self.dependency_digest(environment):
                return f"dependencies changed in environment {environment}"
        return None

    def _approved(
        self, record: CarryRecord, carried: list[str], why: dict[str, str]
    ) -> RunRecord | None:
        """Hold the run for its owner when the tasks that stayed open lift its ceiling over the
        approval line, unless one of them has been asked about already."""
        tasks = self._tasks()
        reopened = [name for name in carried if tasks[name].state is not TaskState.ACCEPTED]
        if not reopened:
            return None
        shares = record.shares()
        now = open_ceiling_usd(
            self.manifest, {name for name in carried if name not in reopened}, shares
        )
        approved = open_ceiling_usd(self.manifest, set(carried), shares)
        names = ", ".join(reopened)
        if not over_line(now) or any(self._held(name) for name in reopened):
            self._say(
                f"tasks {names} run again, so the ceiling is ${now}, not the ${approved} approved"
            )
            return None
        first = tasks[reopened[0]]
        detail = (
            f"{names} could not be carried from run {record.from_run} "
            f"({why.get(reopened[0], 'it was left open')}); running them lifts the ceiling "
            f"from ${approved} to ${now}, over the ${RUN_APPROVAL_USD} approval line"
        )
        first = self._move(first, TaskState.READY, "its carried commit cannot be used")
        self._block(first, detail)
        return self._move_run(RunState.NEEDS_INPUT, f"blocked tasks: {reopened[0]}")
