"""A worker that runs each attempt as an agent session in a sandbox behind the metering gateway."""

import json
import os
import re
import stat
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Assignment
from relay_domain.loading import load_json
from relay_domain.manifest import Budget, Execution
from relay_domain.money import format_usd, from_nanos, to_nanos
from relay_domain.results import ResultStatus, TaskResult
from relay_gateway.admission import AttemptBinding
from relay_gateway.pricing import UnknownModelError
from relay_gateway.serve import Limits, Serving
from relay_worker.models import EFFORTS, AssignmentFile, Evidence, Report, Route, SessionFile
from relay_worker.sandbox import IN_DIR, Sandbox

STANDARD_MODEL = "claude-sonnet-5-5"
STANDARD_ROUTE = Route(
    model=STANDARD_MODEL, effort="medium", max_output_tokens=16_000, max_turns=60
)
DEFAULT_ROUTES: Mapping[str, Route] = {
    "standard-code@1": STANDARD_ROUTE,
    "grounded-writing@1": STANDARD_ROUTE,
}
AGENT_MAIN = Path(__file__).with_name("agent_main.py")
MAX_RESULT_BYTES = 1 << 20
MAX_SESSION_BYTES = 1 << 20
CREDENTIAL_GRACE = timedelta(minutes=1)


class RouteError(Exception):
    pass


def _unreadable(path: Path, reason: str) -> WorkerCrashError:
    return WorkerCrashError(f"the agent's {path.name} {reason}")


def read_untrusted(path: Path, limit: int) -> bytes:
    """Read a regular file the sandboxed process wrote, never following a link, up to `limit`."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise _unreadable(path, "is missing") from None
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise _unreadable(path, "is not a regular file")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise _unreadable(path, f"is larger than {limit} bytes")
    return data


def _session(out: Path) -> SessionFile | None:
    try:
        text = read_untrusted(out / "session.json", MAX_SESSION_BYTES).decode("utf-8")
        return SessionFile.model_validate(load_json(text))
    except (WorkerCrashError, ValueError, RecursionError):
        return None


def _report(out: Path) -> Report:
    path = out / "result.json"
    data = read_untrusted(path, MAX_RESULT_BYTES)
    try:
        return Report.model_validate(load_json(data.decode("utf-8")))
    except (ValueError, RecursionError) as error:
        detail = str(error).splitlines()[0] if isinstance(error, ValidationError) else str(error)
        raise WorkerCrashError(f"the agent's result.json is invalid: {detail}") from error


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", name)[:80]


class SdkWorker:
    def __init__(
        self,
        sandbox: Sandbox,
        gateway: Serving,
        commit: Callable[[Path, str], str],
        *,
        budget: Budget,
        execution: Execution,
        month_limit_usd: Decimal,
        evidence_dir: Path,
        routes: Mapping[str, Route] = DEFAULT_ROUTES,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sandbox = sandbox
        self._gateway = gateway
        self._commit = commit
        self._budget = budget
        self._timeout = execution.max_attempt_hours * 3600
        self._month_nanos = to_nanos(month_limit_usd)
        self._evidence = evidence_dir
        self._routes = dict(routes)
        self._clock = clock
        for policy, route in self._routes.items():
            self._check(policy, route)

    def _check(self, policy: str, route: Route) -> None:
        try:
            efforts = self._gateway.catalog.price(route.model).efforts or EFFORTS
        except UnknownModelError as error:
            raise RouteError(f"{policy}: {error}") from error
        if route.effort not in efforts:
            raise RouteError(f"{policy}: {route.model} has no effort {route.effort}")

    def work(self, assignment: Assignment) -> TaskResult:
        task = assignment.task
        route = self._routes.get(task.route_policy)
        if route is None:
            raise RouteError(f"no route for policy {task.route_policy}")
        binding = AttemptBinding(
            run_id=assignment.run_id,
            task_id=task.id,
            attempt_id=assignment.attempt_id,
            month=self._clock().strftime("%Y-%m"),
            model=route.model,
            max_output_tokens=route.max_output_tokens,
        )
        task_nanos = to_nanos(task.model_budget_usd)
        limits = Limits(
            attempt=task_nanos,
            task=task_nanos,
            run=to_nanos(self._budget.model_usd),
            month=self._month_nanos,
        )
        stem = (
            self._evidence / _safe(assignment.run_id) / _safe(f"{task.id}-{assignment.attempt_id}")
        )
        stem.parent.mkdir(parents=True, exist_ok=True)
        facts: dict[str, Any] = {"outcome": "crashed"}
        token = self._gateway.issue(binding, limits, self._timeout_ttl())
        try:
            return self._attempt(assignment, route, token, stem, facts)
        except Exception as error:
            facts["detail"] = f"{type(error).__name__}: {error}"[:500]
            raise
        finally:
            self._gateway.revoke(binding)
            facts["drained"] = self._gateway.drain(binding)
            self._write_evidence(assignment, route, binding, stem, facts)

    def _timeout_ttl(self) -> timedelta:
        return timedelta(seconds=self._timeout) + CREDENTIAL_GRACE

    def _attempt(
        self, assignment: Assignment, route: Route, token: str, stem: Path, facts: dict[str, Any]
    ) -> TaskResult:
        task = assignment.task
        with tempfile.TemporaryDirectory(prefix="relay-worker-") as scratch:
            inbox, out = Path(scratch, "in"), Path(scratch, "out")
            inbox.mkdir()
            out.mkdir()
            description = AssignmentFile(
                task_id=task.id,
                attempt=assignment.number,
                goal=task.goal,
                brief=assignment.brief,
                writable_paths=task.writable_paths,
                feedback=assignment.feedback,
                model=route.model,
                effort=route.effort,
                max_output_tokens=route.max_output_tokens,
                max_turns=route.max_turns,
                result_schema=Report.model_json_schema(),
            )
            (inbox / "assignment.json").write_text(description.model_dump_json(), encoding="utf-8")
            log = stem.parent / f"{stem.name}.log"
            facts["log"] = str(log)
            status = self._sandbox.run(
                ["python", f"{IN_DIR}/agent_main.py"],
                assignment.tree,
                env={"RELAY_ATTEMPT_TOKEN": token},
                files={"agent_main.py": AGENT_MAIN, "assignment.json": inbox / "assignment.json"},
                out=out,
                gateway_port=self._gateway.port,
                timeout_seconds=self._timeout,
                log=log,
            )
            facts["exit_status"] = status
            facts["timed_out"] = status is None
            session = _session(out)
            if session is not None:
                facts |= {
                    "turns": session.turns,
                    "sdk_cost_usd": session.total_cost_usd,
                    "sdk_usage": session.usage,
                    "sdk_model_usage": session.model_usage,
                    "stop_reason": session.stop_reason,
                    "session_subtype": session.subtype,
                }
            if status is None:
                raise WorkerCrashError(f"the agent was killed after {self._timeout} seconds")
            if status != 0:
                why = f": {'; '.join(session.errors)}" if session and session.errors else ""
                raise WorkerCrashError(f"the agent exited with status {status}{why}")
            report = _report(out)
        commit = None
        if report.status is ResultStatus.CANDIDATE:
            commit = self._commit(assignment.tree, f"{task.id}: {report.summary}")
            facts["commit"] = commit
        facts["outcome"] = report.status.value
        return TaskResult(candidate_commit=commit, **report.model_dump())

    def _write_evidence(
        self,
        assignment: Assignment,
        route: Route,
        binding: AttemptBinding,
        stem: Path,
        facts: dict[str, Any],
    ) -> None:
        spent = self._gateway.spent(binding)
        evidence = Evidence(
            run_id=assignment.run_id,
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            number=assignment.number,
            model=route.model,
            effort=route.effort,
            max_output_tokens=route.max_output_tokens,
            max_turns=route.max_turns,
            requests=spent.requests,
            refused=spent.refused,
            unresolved=spent.unresolved,
            input_tokens=spent.input_tokens,
            output_tokens=spent.output_tokens,
            ledger_nanos=spent.nanos,
            ledger_usd=format_usd(from_nanos(spent.nanos)),
            **facts,
        )
        (stem.parent / f"{stem.name}.json").write_text(
            json.dumps(evidence.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8"
        )
