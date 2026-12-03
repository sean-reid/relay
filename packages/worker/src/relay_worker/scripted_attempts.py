"""The worker of `relay-worker --script`: the controller's scripted worker, with an evidence record
that says the attempt spent nothing."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.scripted import Script, ScriptedWorker
from relay_controller.worker import Assignment
from relay_domain.results import TaskResult
from relay_store.evidence import EvidenceStore, FileEvidence
from relay_store.scratch import Scratch
from relay_worker.models import Evidence, encode_evidence

SCRIPTED = "scripted"
STARTED = "scripted: attempts replay a script, no model is called, and nothing is spent"
LOG = logging.getLogger("relay_worker")


class ScriptedAttempts:
    """Plays `script` for every attempt and records each one as evidence with zero cost.

    The evidence names `scripted` as its model and effort, so no reader mistakes it for a real
    attempt. Only file edits are applied and nothing from the task tree runs, so held-out files
    stay as secret as they are for the checks.
    """

    isolated = True

    def __init__(
        self,
        script: Script,
        commit: Callable[[Path, str], str],
        scratch: Scratch,
        evidence: EvidenceStore,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._worker = ScriptedWorker(script, commit)
        self._local = FileEvidence(scratch)
        self._evidence = evidence
        self._clock = clock

    def work(self, assignment: Assignment) -> TaskResult:
        try:
            result = self._worker.work(assignment)
        except Exception as error:
            self._record(assignment, "crashed", f"{type(error).__name__}: {error}"[:500], None)
            raise
        except BaseException:
            self._record(assignment, "interrupted", "the attempt was interrupted", None)
            raise
        self._write(assignment, result.status.value, "", result.candidate_commit)
        return result

    def _record(
        self, assignment: Assignment, outcome: str, detail: str, commit: str | None
    ) -> None:
        """The evidence of an attempt that did not finish; a failure to write it is logged."""
        try:
            self._write(assignment, outcome, detail, commit)
        except Exception as error:
            LOG.warning("evidence was not written: %s: %s", type(error).__name__, error)

    def _write(self, assignment: Assignment, outcome: str, detail: str, commit: str | None) -> None:
        """Write the attempt's evidence locally and to the store; a failure raises."""
        record = Evidence(
            run_id=assignment.run_id,
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            number=assignment.number,
            rung=assignment.rung,
            model=SCRIPTED,
            effort=SCRIPTED,
            max_output_tokens=0,
            max_turns=0,
            outcome=outcome,
            month=self._clock().strftime("%Y-%m"),
            detail=detail,
            commit=commit,
        )
        ids = (assignment.run_id, assignment.task.id, assignment.attempt_id)
        data = encode_evidence(record)
        self._local.write(*ids, data)
        self._evidence.write(*ids, data)
