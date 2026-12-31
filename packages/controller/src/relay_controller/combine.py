"""The step that checks the run's combined candidate once every task is accepted."""

from relay_controller.breaking import Breaking
from relay_controller.combined_cuts import CombinedCuts
from relay_controller.crashes import DiskFullError, unattributed
from relay_controller.lean_cache import used_by
from relay_controller.lean_reuse import Reuse, earlier_passes, stamped
from relay_controller.session import ControllerError
from relay_controller.verify import (
    Verdict,
    all_passed,
    checked,
    describe,
    discarded_problems,
    held_out_problems,
    protected_problems,
    record_held_out_paths,
    reserved_problems,
)
from relay_domain.acceptance import CheckDefinition
from relay_domain.identifiers import may_write
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.tasks import CandidateRecord
from relay_store.gitio import GitError

UNJUDGED = "the combined check could not be run to a verdict, so the controller will try again"


class Combining(CombinedCuts, Breaking):
    def _run_definitions(self) -> list[CheckDefinition]:
        definitions: dict[str, CheckDefinition] = {}
        for task in self.manifest.tasks:
            for check_id in task.acceptance_checks:
                definitions.setdefault(check_id, self.acceptance.check(check_id))
        return list(definitions.values())

    def _owners(self) -> dict[str, str]:
        owners: dict[str, str] = {}
        for task in self.manifest.tasks:
            for check_id in task.acceptance_checks:
                owners.setdefault(check_id, task.id)
        return owners

    def _reuse(self, candidate: CandidateRecord) -> Reuse | None:
        """The accepted attempts' Lean passes, or none when they cannot be read."""
        try:
            earlier = earlier_passes(
                lambda task_id: self.records.attempts(self.run_id, task_id),
                candidate,
                self.run_id,
                self.revision,
                {
                    task_id: record.carried
                    for task_id, record in self._tasks().items()
                    if record.carried is not None
                },
            )
            return Reuse(earlier, self._owners(), self.fingerprints)
        except Exception:
            return None

    def _combined(self) -> RunRecord:
        if (held := self._held_for_cuts()) is not None:
            return held
        if self.record.state is RunState.RUNNING:
            self._move_run(RunState.VERIFYING, "every task was accepted")
        candidate = self._candidate()
        definitions = self._run_definitions()
        try:
            changed = self.workspace.changed_paths(self.record.source_commit, candidate.head)
            violations = (
                reserved_problems(changed)
                + discarded_problems({item.environment for item in definitions}, changed)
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
        try:
            with used_by(self.run_id, "", self.notifier):
                checks = stamped(
                    self.fingerprints,
                    checked(
                        self.workspace,
                        definitions,
                        candidate.head,
                        "combined",
                        self.directory,
                        "combined",
                        self.runner,
                        self.held_out,
                        owners=self._owners(),
                        reuse=self._reuse(candidate),
                        base=self.record.source_commit,
                        touched=tuple(
                            path
                            for path in changed
                            if any(
                                may_write(task.writable_paths, path) for task in self.manifest.tasks
                            )
                        ),
                    ),
                )
        except (DiskFullError, OSError) as error:
            if unattributed(error) and (asked := self._held_short(candidate)) is not None:
                return asked
            raise
        judged, question = self._counted_cuts(candidate, checks)
        self.records.save_candidate(judged)
        if all_passed(checks):
            self._break(candidate, definitions)
            return self._move_run(
                RunState.PUBLISHING,
                f"the combined candidate {candidate.head} passed every check",
                ("candidate.json",),
            )
        if question is not None:
            return self._ask_about_cuts(question)
        if self.enduring and not Verdict(checks=checks).refuted:
            raise ControllerError(UNJUDGED)
        return self._move_run(
            RunState.FAILED,
            f"the combined candidate did not pass: {describe(checks)}",
            ("candidate.json",),
        )
