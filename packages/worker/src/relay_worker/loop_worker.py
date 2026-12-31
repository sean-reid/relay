"""The worker of a loop that serves many runs: each attempt gets its own run's settings."""

from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from relay_controller.crashes import DISK_SHORT_ATTEMPT, is_network_outage, unattributed
from relay_controller.dockerio import SandboxError
from relay_controller.environments import Sandboxes
from relay_controller.scripted import ModelDeniedError, OutageError
from relay_controller.worker import HOST_STOPPED, Assignment, AttemptHeldError
from relay_domain.breaker import BreakerReport
from relay_domain.results import TaskResult
from relay_domain.review import ReviewVerdict
from relay_domain.splitting import SplitPlan
from relay_gateway.admission import attempt_scope
from relay_gateway.runtime import ANSWERED, AWAY, DENIED, LIMITED, REFUSED
from relay_gateway.serve import Serving
from relay_store.evidence import EVIDENCE_DIRECTORY, EvidenceStore
from relay_store.inputs import Inputs
from relay_store.records import Records
from relay_store.scratch import Scratch
from relay_worker.disk_hold import DISK_DETAIL
from relay_worker.models import Route
from relay_worker.sdk_worker import FundsHeldError, MonthClosedError, SdkWorker
from relay_worker.spend import Seeding

SHARED_NOTE = (
    ", or was met while attempts running at the same time held part of it; the run tries "
    "again when they end"
)


class LoopWorker:
    """Works one attempt at a time through an `SdkWorker` built from the run's manifest.

    The gateway and its seeding are the loop's, shared by every attempt and created once.
    `serve` returns them, starting them if they are not up. `month_soft` is told the run of an attempt
    refused, by the month or the run's funds, only for funds that attempts beside it held.
    `month_closed` is told the month when the month's limit refused a request of an attempt,
    whether the attempt then ends or returns the candidate it had handed in, and `provider_failed` when an
    attempt that produced no candidate met a provider that was away or refused the key, or the
    network was. `provider_limited` is told the kind of spend limit an attempt reached. `key_denied` says whether the provider now denies the key itself, which turns a model denial into an outage. `docker_failed` is told when an attempt ends in a Docker error. `host_stopped` says the host cut the attempt off to stop, which ends it as held whatever it returned or raised, and `disk_full` is shown the error of an attempt and says whether the machine's disk is full, which sets the attempt aside.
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
        month_closed: Callable[[str], object] = lambda month: None,
        month_soft: Callable[[str], object] = lambda run_id: None,
        provider_failed: Callable[[], None] = lambda: None,
        provider_limited: Callable[[str], None] = lambda kind: None,
        key_denied: Callable[[str, datetime], bool] = lambda run_id, now: False,
        provider_served: Callable[[], None] = lambda: None,
        docker_failed: Callable[[], None] = lambda: None,
        host_stopped: Callable[[], bool] = lambda: False,
        disk_full: Callable[[Exception], bool] = lambda error: False,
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
        self._month_closed = month_closed
        self._month_soft = month_soft
        self._provider_failed = provider_failed
        self._provider_limited = provider_limited
        self._key_denied = key_denied
        self._provider_served = provider_served
        self._docker_failed = docker_failed
        self._host_cut = host_stopped
        self._disk_full = disk_full

    def host_stopped(self) -> bool:
        return self._host_cut()

    def work(self, assignment: Assignment) -> TaskResult:
        found = self._attempt(assignment, planning=False)
        assert isinstance(found, TaskResult)
        return found

    def plan(self, assignment: Assignment) -> SplitPlan:
        found = self._attempt(assignment, planning=True)
        assert isinstance(found, SplitPlan)
        return found

    def break_result(self, assignment: Assignment) -> BreakerReport:
        found = self._attempt(assignment, planning=False, breaking=True)
        assert isinstance(found, BreakerReport)
        return found

    def review(self, assignment: Assignment) -> ReviewVerdict:
        found = self._attempt(assignment, planning=False, reviewing=True)
        assert isinstance(found, ReviewVerdict)
        return found

    def _attempt(
        self,
        assignment: Assignment,
        *,
        planning: bool,
        breaking: bool = False,
        reviewing: bool = False,
    ) -> TaskResult | SplitPlan | BreakerReport | ReviewVerdict:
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
            month_ends_attempt=True,
            month_closed=self._month_closed,
            host_stopped=self._host_cut,
            live=self._records.save_live,
        )
        scope = attempt_scope(assignment.run_id, assignment.task.id, assignment.attempt_id)
        try:
            result: TaskResult | SplitPlan | BreakerReport | ReviewVerdict
            if reviewing:
                result = worker.review(assignment)
            elif breaking:
                result = worker.break_result(assignment)
            elif planning:
                result = worker.plan(assignment)
            else:
                result = worker.work(assignment)
        except MonthClosedError as closed:
            if closed.settled_short:
                self._month_closed(month)
                note = ""
            else:
                self._month_soft(assignment.run_id)
                note = SHARED_NOTE
            raise AttemptHeldError(f"{closed}{note}") from closed
        except FundsHeldError:
            self._month_soft(assignment.run_id)
            raise
        except Exception as error:
            if self._host_cut():
                raise AttemptHeldError(HOST_STOPPED) from error
            if self._disk_full(error):
                raise AttemptHeldError(
                    DISK_SHORT_ATTEMPT if unattributed(error) else DISK_DETAIL
                ) from error
            if isinstance(error, SandboxError):
                self._docker_failed()
            if is_network_outage(error):
                self._provider_failed()
            if isinstance(error, ModelDeniedError):
                if self._key_denied(assignment.run_id, self._clock()):
                    raise OutageError(
                        f"the provider denies the key access to its API: {error}"
                    ) from error
                raise
            self._note_provider(gateway, scope)
            raise
        has_candidate = isinstance(result, TaskResult) and result.candidate_commit is not None
        if self._host_cut() and not has_candidate:
            raise AttemptHeldError(HOST_STOPPED)
        if isinstance(result, TaskResult) and result.candidate_commit is None:
            self._note_provider(gateway, scope)
        else:
            self._note_served(gateway, scope)
        return result

    def _note_served(self, gateway: Serving, scope: str) -> None:
        if gateway.provider_outcome(scope) == ANSWERED and gateway.provider_served(scope):
            self._provider_served()

    def _note_provider(self, gateway: Serving, scope: str) -> None:
        if gateway.provider_outcome(scope) in (AWAY, REFUSED, DENIED):
            self._provider_failed()
        elif gateway.provider_outcome(scope) == LIMITED and (
            limit := gateway.provider_limit(scope)
        ):
            self._provider_limited(limit[0])
        else:
            self._note_served(gateway, scope)
