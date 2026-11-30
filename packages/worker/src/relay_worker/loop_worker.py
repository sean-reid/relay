"""The worker of a loop that serves many runs: each attempt gets its own run's settings."""

from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from relay_controller.environments import Sandboxes
from relay_controller.worker import Assignment
from relay_domain.results import TaskResult
from relay_gateway.serve import Serving
from relay_store.evidence import EVIDENCE_DIRECTORY, EvidenceStore
from relay_store.inputs import Inputs
from relay_store.records import Records
from relay_store.scratch import Scratch
from relay_worker.models import Route
from relay_worker.sdk_worker import SdkWorker
from relay_worker.spend import Seeding


class LoopWorker:
    """Works one attempt at a time through an `SdkWorker` built from the run's manifest.

    The gateway and its seeding are the loop's, shared by every attempt and created once.
    `serve` returns them, starting them if they are not up.
    """

    isolated = True

    def __init__(
        self,
        records: Records,
        inputs: Inputs,
        scratch: Scratch,
        sandboxes: Sandboxes,
        serve: Callable[[], tuple[Serving, Seeding]],
        commit: Callable[[Path, str], str],
        *,
        month_limit_usd: Decimal,
        evidence: EvidenceStore,
        routes: Mapping[str, Route],
        clock: Callable[[], datetime],
    ) -> None:
        self._records = records
        self._inputs = inputs
        self._scratch = scratch
        self._sandboxes = sandboxes
        self._serve = serve
        self._commit = commit
        self._month_limit_usd = month_limit_usd
        self._evidence = evidence
        self._routes = routes
        self._clock = clock

    def work(self, assignment: Assignment) -> TaskResult:
        gateway, seeding = self._serve()
        manifest = self._inputs.manifest(self._records.run(assignment.run_id).input_revision)
        month = self._clock().strftime("%Y-%m")
        seeding.before_attempt(assignment.run_id, month)
        worker = SdkWorker(
            self._sandboxes,
            gateway,
            self._commit,
            budget=manifest.budget,
            execution=manifest.execution,
            month_limit_usd=self._month_limit_usd,
            evidence_dir=self._scratch.run_directory(assignment.run_id) / EVIDENCE_DIRECTORY,
            evidence=self._evidence,
            routes=self._routes,
            clock=self._clock,
            month=month,
        )
        return worker.work(assignment)
