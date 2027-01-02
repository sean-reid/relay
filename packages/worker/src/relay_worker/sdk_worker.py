"""A worker that runs each attempt as an agent session in a sandbox behind the metering gateway."""

import json
import logging
import os
import signal
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from relay_controller.container import (
    DockerSandbox,
    MemoryKilledError,
    OverfilledError,
    SetupOverfilledError,
)
from relay_controller.environments import Sandboxes, sandbox_of
from relay_controller.sandbox_labels import attempt_key, attempting
from relay_controller.sandbox_usage import discard, take
from relay_controller.scripted import (
    LimitLoweredError,
    ModelDeniedError,
    OutageError,
    ProviderRefusedError,
    SpendLimitError,
    WorkerCrashError,
)
from relay_controller.work_copy import told
from relay_controller.worker import (
    Assignment,
    AttemptHeldError,
    BreakerCappedError,
    ReviewCappedError,
)
from relay_domain.breaker import BreakerReport
from relay_domain.conventional import choose
from relay_domain.escalation import NO_ESCALATION
from relay_domain.manifest import BREAKER_TASK, Budget, Execution, Task, TaskKind
from relay_domain.money import format_usd, from_nanos, to_nanos
from relay_domain.pricing import PriceCatalog, UnknownModelError
from relay_domain.progress import LiveStatus, LiveStep
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.review import ReviewVerdict
from relay_domain.routes import DEFAULT_ROUTES, Route, known_policies
from relay_domain.scopes import budget_words
from relay_domain.splitting import SplitPlan
from relay_gateway.admission import AttemptBinding, month_scope
from relay_gateway.runtime import ANSWERED, AWAY, BILLING, DENIED, LIMITED, REFUSED
from relay_gateway.serve import FundsRefusal, Limits, Serving, Spent
from relay_store.evidence import (
    FUNDS_HELD,
    NOT_STARTED,
    PROVISIONAL_DETAIL,
    EvidenceStore,
    Stored,
    evidence_stem,
)
from relay_worker.activity import Activity
from relay_worker.agent_files import _breaker, _plan, _report, _review, _session
from relay_worker.attempt_time import attempt_seconds
from relay_worker.diffstat import Diffstats
from relay_worker.live import Following, LiveWatch
from relay_worker.models import (
    EFFORTS,
    AssignmentFile,
    Evidence,
    Report,
    ShownReport,
    breaker_schema,
    encode_evidence,
    plan_schema,
    review_schema,
)
from relay_worker.no_result import (
    cut_at_a_limit,
    ended_without_result,
    failure,
    over_the_limit,
    reason,
)
from relay_worker.request_journal import AttemptJournals, full_sync
from relay_worker.sandbox import IN_DIR, TOKEN_FILE, Sandbox

AGENT_MAIN = Path(__file__).with_name("agent_main.py")
MAX_SUBJECT = 200
TIME_LIMIT_ADVICE = (
    "The session ran out of time. Finish in less time or in smaller steps: do the most "
    "important part first and leave the rest for a later attempt."
)
SCRATCH_ADVICE = (
    "The session wrote more to the disk than it may and was ended. Keep build outputs and "
    "temporary files in /tmp, and write less."
)
CREDENTIAL_GRACE = timedelta(minutes=1)
INTERRUPT_DRAIN_SECONDS = 3.0
PROVISIONAL_SECONDS = 2.0
MARKER_SECONDS = 10.0
UNMARK_SECONDS = 5.0
LOG = logging.getLogger("relay_worker")


class RouteError(Exception):
    pass


class AgentRunError(WorkerCrashError):
    """The agent's session ended in a way no result came out of. The result it wrote, and the
    commit made from it, raise their own errors."""


class AgentLimitError(AgentRunError, LimitLoweredError):
    """The agent's container was killed by a memory limit this machine had lowered."""


class TimedOutError(AgentRunError):
    pass


class MonthClosedError(Exception):
    """The month's limit refused a request of an attempt that `month_ends_attempt` covers, and the
    attempt handed in no candidate. Only the month turning, or a larger limit, ends that, so the
    attempt is the infrastructure's and the owner is not asked. A candidate handed in before the
    refusal is returned instead, and `month_closed` hears of the month. `settled_short` says
    whether the spend already settled left too little for the refused request, rather than
    funds that attempts running at the same time held."""

    def __init__(self, message: str, settled_short: bool = True) -> None:
        super().__init__(message)
        self.settled_short = settled_short


class FundsHeldError(AttemptHeldError):
    """The run's funds refused a request only because attempts running beside this one hold
    them. The attempt ends with no count against the task, which waits for those attempts."""


FUNDS_HELD_NOTE = "; attempts running at the same time hold part of it, so the task waits for them"


def month_closed_message(month: str) -> str:
    return f"the limit for {month} is reached"


def check_route(catalog: PriceCatalog, policy: str, route: Route) -> None:
    """Refuse a route whose model the catalog does not price, whose effort the model lacks, or
    whose output ceiling the model cannot honor."""
    try:
        price = catalog.price(route.model)
    except UnknownModelError as error:
        raise RouteError(f"{policy}: {error}") from error
    if route.effort not in (price.efforts or EFFORTS):
        raise RouteError(f"{policy}: {route.model} has no effort {route.effort}")
    if route.max_output_tokens > price.max_output_tokens:
        raise RouteError(
            f"{policy}: {route.max_output_tokens} output tokens exceeds the "
            f"{price.max_output_tokens} {route.model} allows"
        )


def _crash_detail(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"[:500]


def _subject(task: Task, report: Report) -> tuple[str, bool]:
    """The commit subject, and whether the worker's own words were refused and replaced."""
    chosen = choose(
        task.change_type,
        task.id,
        subject_text=report.subject,
        summary=report.summary,
        goal=task.goal,
        neutral="agent changes",
    )
    return chosen.subject, chosen.replaced


def _hand_over(path: Path, token: str) -> None:
    """Write the attempt's token where only the agent reads it: agent_main deletes the file
    before it starts anything the model drives."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        handle.write(token)


def _schema(planning: bool, breaking: bool, reviewing: bool) -> dict[str, Any]:
    if breaking:
        return breaker_schema()
    if reviewing:
        return review_schema()
    return plan_schema() if planning else ShownReport.model_json_schema()


def _read(
    out: Path, planning: bool, breaking: bool, reviewing: bool
) -> Report | SplitPlan | BreakerReport | ReviewVerdict:
    if breaking:
        return _breaker(out)
    if reviewing:
        return _review(out)
    return _plan(out) if planning else _report(out)


def _runner(assignment: Assignment) -> list[str]:
    """The interpreter that starts the agent: the image's own, in isolated mode, when the task's
    environment has an install, whose python is first on PATH and may run code at start."""
    if assignment.task.environment in assignment.dependencies:
        return ["/usr/local/bin/python", "-I"]
    return ["python"]


class SdkWorker:
    def __init__(
        self,
        sandbox: Sandbox | Sandboxes,
        gateway: Serving,
        commit: Callable[[Path, str], str],
        *,
        budget: Budget,
        execution: Execution,
        month_limit_usd: Decimal,
        evidence_dir: Path,
        evidence: EvidenceStore | None = None,
        routes: Mapping[str, Route] = DEFAULT_ROUTES,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        month: str | None = None,
        month_ends_attempt: bool = False,
        month_closed: Callable[[str], object] = lambda month: None,
        host_stopped: Callable[[], bool] = lambda: False,
        live: Callable[[LiveStatus], None] | None = None,
    ) -> None:
        self._live = live
        self._host_stopped = host_stopped
        self._month = month
        self._month_closed = month_closed
        self._month_ends_attempt = month_ends_attempt
        self._sandbox = sandbox
        self._gateway = gateway
        self._commit = commit
        self._budget = budget
        self._escalation = execution.escalation
        self._timeout = attempt_seconds(execution.max_attempt_hours * 3600)
        self._month_nanos = to_nanos(month_limit_usd)
        self._evidence = evidence_dir
        self._store = evidence
        self._routes = dict(routes)
        self._clock = clock
        for policy, route in self._routes.items():
            check_route(self._gateway.catalog, policy, route)

    @property
    def isolated(self) -> bool:
        return isinstance(self._sandbox, DockerSandbox | Sandboxes)

    def work(self, assignment: Assignment) -> TaskResult:
        found = self._attempt(assignment, planning=False)
        assert isinstance(found, TaskResult)
        return found

    def plan(self, assignment: Assignment) -> SplitPlan:
        """Plan the split of a code or proof task too big for one attempt. The session reads the
        tree and answers with the plan."""
        if assignment.task.kind not in (TaskKind.CODE, TaskKind.LEAN_PROOF):
            raise RouteError(
                f"task {assignment.task.id} is not a code or proof task, so it is not planned"
            )
        found = self._attempt(assignment, planning=True)
        if isinstance(found, SplitPlan):
            return found
        assert isinstance(found, TaskResult)
        raise AgentRunError(f"no plan came out of the planning attempt: {found.summary}")

    def break_result(self, assignment: Assignment) -> BreakerReport:
        """Try to break the accepted tree in `assignment`, which the caller discards after.

        Raises BreakerCappedError when a budget refused the attempt's funds, and the attempt's own
        error when it did not end with a report.
        """
        found = self._attempt(assignment, planning=False, breaking=True)
        if isinstance(found, BreakerReport):
            return found
        assert isinstance(found, TaskResult)
        if found.budget_spent:
            raise BreakerCappedError(found.summary)
        raise AgentRunError(found.summary)

    def review(self, assignment: Assignment) -> ReviewVerdict:
        """Review the candidate in `assignment` from a fresh session that reads its tree and diff
        and answers with a verdict. Raises ReviewCappedError when a budget refused the attempt's funds,
        and the attempt's own error when it ended without a verdict."""
        found = self._attempt(assignment, planning=False, reviewing=True)
        if isinstance(found, ReviewVerdict):
            return found
        assert isinstance(found, TaskResult)
        if found.budget_spent:
            raise ReviewCappedError(found.summary)
        raise AgentRunError(found.summary)

    def _attempt(
        self,
        assignment: Assignment,
        *,
        planning: bool,
        breaking: bool = False,
        reviewing: bool = False,
    ) -> TaskResult | SplitPlan | BreakerReport | ReviewVerdict:
        task = assignment.task
        route = self._routes.get(assignment.route_policy)
        if route is None:
            raise RouteError(
                f"no route for policy {assignment.route_policy}; "
                f"the known ones are {known_policies(list(self._routes))}"
            )
        binding = AttemptBinding(
            run_id=assignment.run_id,
            task_id=task.id,
            attempt_id=assignment.attempt_id,
            month=self._month or self._clock().strftime("%Y-%m"),
            model=route.model,
            max_output_tokens=route.max_output_tokens,
            rung=assignment.rung,
        )
        task_nanos, run_nanos = self._funds(task, assignment.rung)
        limits = Limits(attempt=task_nanos, task=task_nanos, run=run_nanos, month=self._month_nanos)
        stem = evidence_stem(self._evidence, assignment.run_id, task.id, assignment.attempt_id)
        stem.parent.mkdir(parents=True, exist_ok=True)
        for directory in (stem.parent, stem.parent.parent, stem.parent.parent.parent):
            _sync_directory(directory)
        if isinstance(self._gateway.journal, AttemptJournals):
            self._gateway.journal.open(binding.run_id, task.id, binding.attempt_id, limits.attempt)
        facts: dict[str, Any] = {
            "outcome": "crashed",
            "detail": PROVISIONAL_DETAIL,
            "log": str(_beside(stem, ".log")),
            "month": binding.month,
            "drained": False,
            "held_nanos": limits.attempt,
            "held_usd": format_usd(from_nanos(limits.attempt)),
        }
        if breaking:
            token = uuid4().hex
            marker = self._encode(assignment, route, {**facts, "marker": token})
            self._mark(assignment, route, facts, marker, token)
            try:
                self._keep_file(stem, marker)
            except BaseException as error:
                ids = (assignment.run_id, assignment.task.id, assignment.attempt_id)
                self._unmark(
                    ids, assignment, route, facts, token, f"{type(error).__name__}: {error}"
                )
                raise
        else:
            marker = self._write(assignment, route, stem, facts)
            self._hand_off(assignment, marker, facts, PROVISIONAL_SECONDS)
        token = self._gateway.issue(binding, limits, self._timeout_ttl())
        step = (
            LiveStep.REVIEWING if reviewing else LiveStep.PLANNING if planning else LiveStep.WORKING
        )
        # A planner's and a reviewer's copies are thrown away, so they change nothing.
        activity = Activity(
            Diffstats(assignment.tree) if step is LiveStep.WORKING else None, hidden=(token,)
        )
        try:
            with self._following(assignment, binding, step, activity) as following:
                report: Report | SplitPlan | BreakerReport | ReviewVerdict | None = None
                failure: Exception | None = None
                try:
                    following.start()
                    report = self._run(
                        assignment, route, token, activity, facts, planning, breaking, reviewing
                    )
                except Exception as error:
                    if self._host_stopped():
                        self._interrupted(assignment, route, stem, binding, facts, error)
                        raise
                    failure = error
                    facts["detail"] = _crash_detail(error)
                except BaseException:
                    self._interrupted(assignment, route, stem, binding, facts)
                    raise
                with _signals_held(redeliver=True):
                    try:
                        return self._finish(
                            assignment, route, stem, binding, facts, report, failure
                        )
                    finally:
                        following.stop()
        finally:
            activity.close()

    def _following(
        self, assignment: Assignment, binding: AttemptBinding, step: LiveStep, activity: Activity
    ) -> Following:
        """The breaker is no task of the run, so nothing shows it."""
        if self._live is None or assignment.task.id == BREAKER_TASK:
            return Following(None)
        return Following(
            LiveWatch(
                self._live,
                lambda: self._gateway.progress(binding),
                run_id=assignment.run_id,
                task_id=assignment.task.id,
                attempt=assignment.number,
                step=step,
                look=activity.look,
                # The API ages these against real time, and `self._clock` is not read off-thread.
                clock=lambda: datetime.now(UTC),
            )
        )

    def _interrupted(
        self,
        assignment: Assignment,
        route: Route,
        stem: Path,
        binding: AttemptBinding,
        facts: dict[str, Any],
        error: Exception | None = None,
    ) -> None:
        """Settle and record an attempt that was cut short: by a signal, or by the host removing
        its containers to stop. The error that ended it, if any, is kept in the detail."""
        detail = "the attempt was interrupted"
        if error is not None:
            detail = f"{detail}: {_crash_detail(error)}"[:500]
        facts |= {"outcome": "interrupted", "detail": detail}
        with _signals_held(redeliver=False):
            with suppress(Exception):
                self._gateway.revoke(binding)
            with suppress(Exception):
                self._settle(binding, facts, INTERRUPT_DRAIN_SECONDS)
            with suppress(Exception):
                self._record(assignment, route, stem, facts)

    def _funds(self, task: Task, rung: int) -> tuple[int, int]:
        """The task's budget and the run's for an attempt on `rung`, in nanodollars. An
        escalated attempt has the escalation's task budget and the run's escalation pool."""
        if task.id == BREAKER_TASK and self._budget.breaker_model_usd is not None:
            cap = to_nanos(self._budget.breaker_model_usd)
            return cap, to_nanos(self._budget.model_usd) + cap
        if not rung:
            return to_nanos(task.model_budget_usd), to_nanos(self._budget.model_usd)
        pool = self._budget.escalation_model_usd
        if self._escalation is None or pool is None:
            raise RouteError(NO_ESCALATION)
        return to_nanos(self._escalation.task_budget_usd), to_nanos(pool)

    def _finish(
        self,
        assignment: Assignment,
        route: Route,
        stem: Path,
        binding: AttemptBinding,
        facts: dict[str, Any],
        report: Report | SplitPlan | BreakerReport | ReviewVerdict | None,
        failure: Exception | None,
    ) -> TaskResult | SplitPlan | BreakerReport | ReviewVerdict:
        """Revoke, read the books, and write the record. A signal that arrives meanwhile is
        raised once the record is written."""
        try:
            self._gateway.revoke(binding)
        except Exception as error:
            facts["detail"] = f"the credential was not revoked: {type(error).__name__}: {error}"
            self._record(assignment, route, stem, facts)
            raise error from failure
        refusal = self._settle(binding, facts)
        result: TaskResult | SplitPlan | BreakerReport | ReviewVerdict | None = None
        if (
            refusal is not None
            and isinstance(report, Report)
            and report.status is ResultStatus.CANDIDATE
        ):
            result = self._keep(assignment, report, refusal, binding, facts)
        if result is not None:
            pass
        elif (
            self._month_ends_attempt
            and refusal is not None
            and refusal.scope == month_scope(binding.month)
        ):
            closed = MonthClosedError(month_closed_message(binding.month), refusal.settled_short)
            facts |= {"outcome": "month_closed", "detail": str(closed), "commit": None}
            self._record(assignment, route, stem, facts)
            raise closed from failure
        elif (
            refusal is not None and not refusal.settled_short and refusal.scope == binding.scopes[1]
        ):
            held = FundsHeldError(f"{_out_of_funds(refusal, binding).summary}{FUNDS_HELD_NOTE}")
            facts |= {"outcome": FUNDS_HELD, "detail": str(held), "commit": None}
            self._record(assignment, route, stem, facts)
            raise held from failure
        elif refusal is not None:
            result = _out_of_funds(refusal, binding)
            earlier = f"; the attempt had also failed: {facts['detail']}" if failure else ""
            facts |= {"outcome": "out_of_funds", "detail": result.summary + earlier, "commit": None}
        elif (
            isinstance(failure, TimedOutError)
            and self._gateway.provider_outcome(binding.attempt_scope) == ANSWERED
        ):
            result = self._ended(
                f"the session ran past its time limit of {self._timeout} seconds and was ended",
                TIME_LIMIT_ADVICE,
            )
            facts |= {"outcome": "failed", "detail": result.summary, "commit": None}
            failure = None
        elif isinstance(failure, OverfilledError | SetupOverfilledError):
            result = self._ended(str(failure), SCRATCH_ADVICE)
            facts |= {"outcome": "failed", "detail": result.summary, "commit": None}
            failure = None
        elif isinstance(report, SplitPlan | BreakerReport | ReviewVerdict):
            facts["outcome"] = (
                "planned"
                if isinstance(report, SplitPlan)
                else "reviewed"
                if isinstance(report, ReviewVerdict)
                else "probed"
            )
            result = report
        elif report is not None:
            try:
                result = self._conclude(assignment, report, facts)
            except Exception as error:
                failure = error
                facts["detail"] = _crash_detail(error)
        self._record(assignment, route, stem, facts)
        if result is None:
            if isinstance(failure, AgentRunError):
                outcome = self._gateway.provider_outcome(binding.attempt_scope)
                if outcome == BILLING:
                    raise OutageError(
                        f"the provider's balance is too low to serve the attempt: {failure}"
                    )
                if outcome == REFUSED:
                    raise ProviderRefusedError(
                        f"the model provider refused the attempt's key: {failure}"
                    )
                if outcome == LIMITED:
                    _, said = self._gateway.provider_limit(binding.attempt_scope) or ("", "")
                    raise SpendLimitError(f"the provider's spend limit is reached: {said}")
                if outcome == DENIED:
                    denial = self._gateway.provider_denial(binding.attempt_scope)
                    raise ModelDeniedError(f"{denial}: {failure}")
                if outcome == AWAY:
                    raise OutageError(f"the model provider did not serve the attempt: {failure}")
            raise failure or RuntimeError("the attempt produced no result")
        return result

    def _keep(
        self,
        assignment: Assignment,
        report: Report,
        refusal: FundsRefusal,
        binding: AttemptBinding,
        facts: dict[str, Any],
    ) -> TaskResult | None:
        """The finished candidate of an attempt whose later request was refused for funds, or
        None when it cannot be committed. A spent month is told to the loop at once and leaves
        the budget unmarked, so the candidate is judged like any other."""
        try:
            result = self._conclude(assignment, report, facts)
        except Exception:
            return None
        facts["detail"] = f"{_out_of_funds(refusal, binding).summary} after the change was in"
        if self._month_ends_attempt and refusal.scope == month_scope(binding.month):
            if refusal.settled_short:
                self._month_closed(binding.month)
            return result
        spent = refusal.settled_short and refusal.scope in binding.scopes[1:]
        return result.model_copy(update={"budget_spent": spent})

    def _ended(self, summary: str, advice: str) -> TaskResult:
        """The failed result of a session that a limit of its own ended."""
        return TaskResult(
            status=ResultStatus.FAILED,
            summary=summary,
            candidate_commit=None,
            artifacts=(),
            checks_claimed=(),
            uncertainties=(),
            proposed_decisions=(),
            next_context=advice,
        )

    def _timeout_ttl(self) -> timedelta:
        return timedelta(seconds=self._timeout) + CREDENTIAL_GRACE

    def _run(
        self,
        assignment: Assignment,
        route: Route,
        token: str,
        activity: Activity,
        facts: dict[str, Any],
        planning: bool,
        breaking: bool,
        reviewing: bool,
    ) -> Report | SplitPlan | BreakerReport | ReviewVerdict:
        task = assignment.task
        with tempfile.TemporaryDirectory(prefix="relay-worker-") as scratch:
            inbox, out = Path(scratch, "in"), Path(scratch, "out")
            inbox.mkdir()
            out.mkdir()
            activity.results(out)
            description = AssignmentFile(
                task_id=task.id,
                kind=task.kind.value,
                attempt=assignment.number,
                goal=task.goal,
                brief=assignment.brief,
                writable_paths=task.writable_paths,
                feedback=assignment.feedback,
                notes=assignment.notes,
                answers=assignment.answers,
                hints=assignment.hints,
                environment_note=assignment.environment_note,
                protected_paths=assignment.protected,
                planning=planning,
                breaking=breaking,
                reviewing=reviewing,
                showing=assignment.showing,
                may_split=assignment.can_split,
                acceptance_checks=task.acceptance_checks,
                environment=task.environment,
                model=route.model,
                effort=route.effort,
                max_output_tokens=route.max_output_tokens,
                max_turns=route.max_turns,
                result_schema=_schema(planning, breaking, reviewing),
            )
            (inbox / "assignment.json").write_text(description.model_dump_json(), encoding="utf-8")
            _hand_over(out / TOKEN_FILE, token)
            sandboxes = self._sandbox
            if assignment.dependencies and isinstance(sandboxes, Sandboxes):
                sandboxes = sandboxes.bound(assignment.dependencies)
            sandbox = sandbox_of(sandboxes, task.environment)
            if isinstance(sandbox, DockerSandbox):
                sandbox = told(sandbox, activity.working_copy)
            discard()
            try:
                with attempting(attempt_key(assignment.run_id, assignment.attempt_id)):
                    status = sandbox.run(
                        [*_runner(assignment), f"{IN_DIR}/agent_main.py"],
                        assignment.tree,
                        env={},
                        files={
                            "agent_main.py": AGENT_MAIN,
                            "assignment.json": inbox / "assignment.json",
                        },
                        out=out,
                        gateway_port=self._gateway.port,
                        timeout_seconds=self._timeout,
                        log=Path(facts["log"]),
                    )
            except MemoryKilledError as killed:
                facts |= {"exit_status": killed.status, "timed_out": False}
                if killed.lowered:
                    raise AgentLimitError(str(killed)) from killed
                raise AgentRunError(str(killed)) from killed
            finally:
                with suppress(FileNotFoundError):
                    (out / TOKEN_FILE).unlink()
                if (used := take()) is not None:
                    facts |= {
                        "peak_memory_bytes": used.peak_memory_bytes,
                        "peak_anon_bytes": used.peak_anon_bytes,
                        "peak_file_bytes": used.peak_file_bytes,
                        "cpu_seconds": used.cpu_seconds,
                    }
            facts["exit_status"] = status
            facts["timed_out"] = status is None
            session = _session(out)
            if session is not None:
                facts |= {
                    "turns": session.turns,
                    "sdk_cost_usd": session.total_cost_usd,
                    "sdk_usage": session.usage,
                    "stop_reason": session.stop_reason,
                    "session_subtype": session.subtype,
                    "responses": session.responses,
                    "output_limit_responses": session.output_limit_responses,
                }
            if status is None:
                if os.path.lexists(out / "result.json"):
                    with suppress(WorkerCrashError):
                        return _read(out, planning, breaking, reviewing)
                raise TimedOutError(f"the agent was killed after {self._timeout} seconds")
            if session is not None and not os.path.lexists(out / "result.json"):
                if cut_at_a_limit(status, session):
                    report = over_the_limit(session, route.max_output_tokens)
                    facts |= {"detail": report.summary, "session_text": session.text}
                    return report
                if ended_without_result(status, session):
                    facts |= {"detail": reason(session), "session_text": session.text}
                    return failure(session)
            if status != 0:
                why = f": {'; '.join(session.errors)}" if session and session.errors else ""
                raise AgentRunError(f"the agent exited with status {status}{why}")
            return _read(out, planning, breaking, reviewing)

    def _conclude(
        self, assignment: Assignment, report: Report, facts: dict[str, Any]
    ) -> TaskResult:
        """Commit a candidate, only after the gateway's books are read."""
        commit = None
        if report.status is ResultStatus.CANDIDATE:
            message, replaced = _subject(assignment.task, report)
            commit = self._commit(assignment.tree, message)
            facts["subject_replaced"] = replaced
            facts["commit"] = commit
        facts["outcome"] = report.status.value
        return TaskResult(candidate_commit=commit, artifacts=(), **report.model_dump())

    def _settle(
        self, binding: AttemptBinding, facts: dict[str, Any], drain_seconds: float = 15
    ) -> FundsRefusal | None:
        """Wait for settlement and read the gateway's books. Never raises."""
        refusal: FundsRefusal | None = None
        try:
            drained = self._gateway.drain(binding, drain_seconds)
            spent: Spent = self._gateway.spent(binding)
            if facts.get("detail") == PROVISIONAL_DETAIL:
                facts["detail"] = ""
            facts |= {
                "drained": drained,
                "requests": spent.requests,
                "refused": spent.refused,
                "unresolved": spent.unresolved,
                "input_tokens": spent.input_tokens,
                "output_tokens": spent.output_tokens,
                "tokens_per_minute": spent.tokens_per_minute,
                "rate_limits": spent.rate_limits,
                "rate_limit_waits": spent.rate_limit_waits,
                "ledger_nanos": spent.nanos,
                "ledger_usd": format_usd(from_nanos(spent.nanos)),
                "held_nanos": spent.held,
                "held_usd": format_usd(from_nanos(spent.held)),
            }
            refusal = self._gateway.funds_refusal(binding)
            if refusal is not None:
                facts |= {
                    "refusal_reason": "funds",
                    "refusal_scope": refusal.scope,
                    "refusal_limit_usd": format_usd(from_nanos(refusal.limit)),
                }
        except Exception as error:
            self._complain(facts, f"settlement bookkeeping failed: {type(error).__name__}: {error}")
        return refusal

    def _write(
        self, assignment: Assignment, route: Route, stem: Path, facts: dict[str, Any]
    ) -> bytes:
        """Replace the attempt's evidence file whole, or leave the earlier one standing."""
        data = self._encode(assignment, route, facts)
        self._keep_file(stem, data)
        return data

    def _encode(self, assignment: Assignment, route: Route, facts: dict[str, Any]) -> bytes:
        evidence = Evidence(
            run_id=assignment.run_id,
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            number=assignment.number,
            rung=assignment.rung,
            model=route.model,
            effort=route.effort,
            max_output_tokens=route.max_output_tokens,
            max_turns=route.max_turns,
            **{**facts, "log": self._logged(facts)},
        )
        return encode_evidence(evidence)

    @staticmethod
    def _keep_file(stem: Path, data: bytes) -> None:
        target = _beside(stem, ".json")
        scratch = _beside(stem, ".json.tmp")
        try:
            with scratch.open("wb") as file:
                file.write(data)
                file.flush()
                full_sync(file.fileno())
            os.replace(scratch, target)
            _sync_directory(target.parent)
        except BaseException:
            with suppress(OSError):
                scratch.unlink()
            raise

    def _record(
        self, assignment: Assignment, route: Route, stem: Path, facts: dict[str, Any]
    ) -> None:
        """Write the attempt's evidence file and hand it to the store. Never raises."""
        try:
            data = self._write(assignment, route, stem, facts)
        except Exception as error:
            self._complain(facts, f"evidence was not written: {type(error).__name__}: {error}")
            return
        self._hand_off(assignment, data, facts)

    def _mark(
        self,
        assignment: Assignment,
        route: Route,
        facts: dict[str, Any],
        data: bytes,
        token: str,
    ) -> None:
        """Store the breaker attempt's provisional evidence before any model call, so a restart
        counts the funds it held even if the final evidence never lands. Refuses when it cannot,
        or when another writer holds the attempt. A marker that may have landed on a failed call
        is replaced by one that held nothing, only if it still carries this call's token. A
        refused write whose object carries the token is this call's own marker, retried after a
        lost reply."""
        if self._store is None:
            raise WorkerCrashError("the breaker needs an evidence store to record its budget")
        ids = (assignment.run_id, assignment.task.id, assignment.attempt_id)
        try:
            placed = self._store.replace(*ids, data, None, within=MARKER_SECONDS)
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            self._unmark(ids, assignment, route, facts, token, message)
            raise OutageError(f"the breaker's budget was not recorded: {message}") from error
        if placed:
            return
        try:
            stored = self._store.read_one(*ids, within=UNMARK_SECONDS)
        except Exception as error:
            raise OutageError(f"the breaker's marker could not be read back: {error}") from error
        if stored is None or not _carries(stored, token):
            raise AttemptHeldError(f"{assignment.attempt_id} is held by another writer")

    def _unmark(
        self,
        ids: tuple[str, str, str],
        assignment: Assignment,
        route: Route,
        facts: dict[str, Any],
        token: str,
        message: str,
    ) -> None:
        """Overwrite the marker with one that held nothing, if the object carries the token of
        the marker sent. Never raises; a marker left standing counts the full budget."""
        assert self._store is not None
        with suppress(Exception):
            stored = self._store.read_one(*ids, within=UNMARK_SECONDS)
            if stored is None or not _carries(stored, token):
                return
            idle = {
                **facts,
                "outcome": NOT_STARTED,
                "detail": f"the attempt did not start: {message}"[:500],
                "held_nanos": 0,
                "held_usd": format_usd(from_nanos(0)),
            }
            self._store.replace(
                *ids,
                self._encode(assignment, route, idle),
                stored.version,
                within=UNMARK_SECONDS,
            )

    def _hand_off(
        self,
        assignment: Assignment,
        data: bytes,
        facts: dict[str, Any],
        within: float | None = None,
    ) -> None:
        """Give the store the evidence just written. With `within`, the record is provisional:
        it is kept only if the attempt has no object yet, for at most `within` seconds of
        retrying, so a late provisional never lands over the final. Never raises."""
        if self._store is None:
            return
        ids = (assignment.run_id, assignment.task.id, assignment.attempt_id)
        try:
            if within is None:
                self._store.write(*ids, data)
            else:
                self._store.replace(*ids, data, None, within=within)
        except Exception as error:
            self._complain(facts, f"evidence was not uploaded: {type(error).__name__}: {error}")

    def _logged(self, facts: dict[str, Any]) -> str:
        """The attempt's log path as the evidence records it: relative to the run directory."""
        return Path(facts["log"]).relative_to(self._evidence.parent).as_posix()

    @staticmethod
    def _complain(facts: dict[str, Any], message: str) -> None:
        LOG.warning("%s", message)
        with suppress(OSError), Path(facts["log"]).open("a", encoding="utf-8") as log:
            log.write(f"relay: {message}\n")


@contextmanager
def _signals_held(*, redeliver: bool) -> Iterator[None]:
    """Hold Ctrl-C and SIGTERM while an attempt's record is written.

    With `redeliver`, each signal that arrived is handed to the handler the process had, once
    the block has finished without an error of its own; a default disposition, or one
    installed outside Python, raises KeyboardInterrupt. Handlers can only be changed from the main thread; elsewhere nothing is
    held.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    arrived: list[int] = []

    def note(signum: int, frame: object) -> None:
        arrived.append(signum)

    saved = [(name, signal.signal(name, note)) for name in (signal.SIGINT, signal.SIGTERM)]
    try:
        yield
    finally:
        for name, handler in saved:
            signal.signal(name, signal.SIG_DFL if handler is None else handler)
    if redeliver:
        handlers: dict[int, Any] = dict(saved)
        for signum in arrived:
            handler = handlers[signum]
            if callable(handler):
                handler(signum, None)
            elif handler is None or handler is signal.SIG_DFL:
                raise KeyboardInterrupt


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        full_sync(descriptor)
    finally:
        os.close(descriptor)


def _carries(stored: Stored, token: str) -> bool:
    try:
        return bool(json.loads(stored.body or b"").get("marker") == token)
    except (ValueError, AttributeError):
        return False


def _beside(stem: Path, suffix: str) -> Path:
    return stem.parent / f"{stem.name}{suffix}"


def _out_of_funds(refusal: FundsRefusal, binding: AttemptBinding) -> TaskResult:
    limit = format_usd(from_nanos(refusal.limit))
    budget = budget_words(refusal.scope) or "a budget"
    return TaskResult(
        status=ResultStatus.FAILED,
        summary=f"the model budget ran out: {budget} has a limit of {limit} USD",
        budget_spent=refusal.scope in binding.scopes[1:],
        candidate_commit=None,
        artifacts=(),
        checks_claimed=(),
        uncertainties=(),
        proposed_decisions=(),
        next_context="",
    )
