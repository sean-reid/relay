"""The step that tries to break the combined result once its checks have passed."""

import shlex
from collections.abc import Sequence
from datetime import UTC
from decimal import Decimal
from typing import Literal

from relay_controller.check_result import Executed
from relay_controller.environments import note_of
from relay_controller.session import Session
from relay_controller.worker import Assignment, Breaker, BreakerCappedError
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.breaker import BreakerRecord, BreakerReport, Finding, Probe, ReportedProbe
from relay_domain.manifest import BREAKER_TASK, Task, TaskKind
from relay_domain.routes import SMALL_CODE
from relay_domain.tasks import CandidateRecord
from relay_store.errors import DamagedBreakerError

PATCH_BYTES = 60_000
LISTED_PATHS = 50
PROBE_SECONDS = 300
ATTEMPT = f"{BREAKER_TASK}-1"
GOAL = (
    "Try to break the accepted result. Look for an input that fails, code that special-cases "
    "the inputs the checks use, an assertion that was weakened or deleted, and a check that a "
    "trivial stub passes. Run the checks and your own probes, then report each probe."
)
HELD_OUT = "held out, so its files and text are not shown"


class Breaking(Session):
    def _break(self, candidate: CandidateRecord, definitions: Sequence[CheckDefinition]) -> None:
        """Try to break the candidate and keep what was tried. Never raises for the breaker's
        own failure: what it finds is advice and holds nothing back."""
        budget = self.manifest.budget.breaker_model_usd
        breaker = self.worker
        if budget is None or not isinstance(breaker, Breaker):
            return
        try:
            if self.records.breaker(self.run_id) is not None:
                return
        except DamagedBreakerError:
            return
        task = self._breaker_task(budget, definitions)
        tree = self.workspace.export(candidate.head, ATTEMPT)
        try:
            assignment = Assignment(
                run_id=self.run_id,
                task=task,
                attempt_id=ATTEMPT,
                number=1,
                route_policy=SMALL_CODE,
                rung=0,
                base_commit=candidate.head,
                tree=tree,
                brief=self.brief,
                showing=self._showing(candidate, definitions),
                environment_note=note_of(task.environment, self.installed.get(task.environment)),
                dependencies=self.installed,
            )
            ended: Literal["finished", "capped", "unfinished"] = "finished"
            report = BreakerReport()
            try:
                report = breaker.break_result(assignment)
            except BreakerCappedError:
                ended = "capped"
            except Exception as error:
                ended = "unfinished"
                self._say(f"the breaker did not finish: {type(error).__name__}")
        finally:
            self.workspace.remove(tree)
        probes = tuple(self._again(probe, candidate.head, task) for probe in report.probes)
        self.records.save_breaker(
            BreakerRecord(
                run_id=self.run_id,
                candidate=candidate.head,
                ended=ended,
                probes=probes,
                saved_at=self.clock().astimezone(UTC),
            )
        )

    def _breaker_task(self, budget: Decimal, definitions: Sequence[CheckDefinition]) -> Task:
        first = self.manifest.tasks[0]
        return Task(
            id=BREAKER_TASK,
            kind=TaskKind.CODE,
            environment=first.environment,
            goal=GOAL,
            writable_paths=("**",),
            model_budget_usd=budget,
            route_policy=SMALL_CODE,
            acceptance_checks=tuple(item.id for item in definitions),
        )

    def _showing(self, candidate: CandidateRecord, definitions: Sequence[CheckDefinition]) -> str:
        """What the breaker reads beside the brief: the files the run changed, the commands of
        the checks, and the diff. A held-out check is named and nothing of it is shown."""
        base = self.record.source_commit
        paths = self.workspace.changed_paths(base, candidate.head)
        listed = ", ".join(paths[:LISTED_PATHS]) + (
            f" and {len(paths) - LISTED_PATHS} more" if len(paths) > LISTED_PATHS else ""
        )
        checks = [
            f"- {item.id}: {HELD_OUT}"
            if item.held_out is not None
            else f"- {item.id}: {shlex.join(item.argv) if item.argv else item.adapter.value}"
            for item in definitions
        ]
        patch = self.workspace.patch(base, candidate.head, PATCH_BYTES)
        diff = patch if patch is not None else "The diff is too large to show; read the files."
        return f"Files changed: {listed}\n\nChecks:\n" + "\n".join(checks) + f"\n\nDiff:\n{diff}"

    def _again(self, probe: ReportedProbe, head: str, task: Task) -> Probe:
        """The probe as kept: a `broke` finding is run once more, in the checks' sandbox, on a
        fresh export of the candidate. A runner that is not isolated never runs a model's
        command, so the break stays a claim."""
        kept = Probe.model_validate(probe.model_dump())
        if kept.finding is not Finding.BROKE or getattr(self.runner, "isolated", False) is not True:
            return kept
        definition = CheckDefinition(
            id="breaker-probe",
            adapter=CheckAdapter.COMMAND,
            version=1,
            environment=task.environment,
            argv=("sh", "-c", kept.command),
            timeout_seconds=PROBE_SECONDS,
        )
        tree = self.workspace.export(head, "breaker-again")
        try:
            done = self.runner.execute(definition, tree, self.directory / "breaker-probe.log")
        except Exception:
            return kept.model_copy(update={"reproduced": False})
        finally:
            self.workspace.remove(tree)
        status = done.status if isinstance(done, Executed) else done[1]
        return kept.model_copy(update={"reproduced": status not in (None, 0)})
