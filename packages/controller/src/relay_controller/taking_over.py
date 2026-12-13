"""Accepting, at the start of a run, the tasks it carries from an earlier one."""

from relay_controller.bundling import keep_bundle, restore
from relay_controller.combine import Combining
from relay_controller.verify import scope_problems
from relay_domain.carry import CARRY_FILE, CarriedTask, CarryRecord
from relay_domain.loading import load_json
from relay_domain.states import TaskState
from relay_store.carry import in_order, problems
from relay_store.gitio import GitError


class TakingOver(Combining):
    def _carried(self) -> CarryRecord | None:
        if all(entry.path != CARRY_FILE for entry in self.inputs.index(self.revision).files):
            return None
        path = self.inputs.input_file(self.revision, CARRY_FILE)
        return CarryRecord.model_validate(load_json(path.read_text("utf-8")))

    def _take_over(self) -> str | None:
        """Accept each carried task with the commit its earlier run kept, in dependency order.

        A task whose commit cannot be restored, whose paths the new run does not allow, or that no
        longer merges stays open, and so does every carried task that builds on it. Returns why the
        run cannot go on when the record does not match what the store holds.
        """
        record = self._carried()
        if record is None or all(
            self._tasks()[item.id].state is not TaskState.PENDING for item in record.carried
        ):
            return None
        faults = problems(
            self.records, self.inputs, self.inputs.index(self.revision), self.manifest
        )
        if faults:
            return f"the carried tasks do not match the store: {'; '.join(faults)}"
        carried = {item.id: item for item in record.carried}
        left_open: set[str] = set()
        for task in in_order(self.manifest):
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
                left_open.add(task.id)
                self._say(f"task {task.id} is not carried from run {record.from_run}: {why}")
        return None

    def _admit(self, from_run: str, item: CarriedTask) -> str | None:
        """Merge the carried commit into the run branch and accept the task, or say why not."""
        commit = item.source.commit
        task = self.manifest.task(item.id)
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
        )
        return None
