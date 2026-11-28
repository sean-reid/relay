"""A worker that runs each attempt as an agent session in a sandbox behind the metering gateway."""

import json
import logging
import math
import os
import signal
import stat
import tempfile
import threading
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from relay_controller.container import DockerSandbox
from relay_controller.environments import Sandboxes
from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Assignment
from relay_domain.conventional import choose
from relay_domain.loading import load_json
from relay_domain.manifest import Budget, Execution, Task
from relay_domain.money import format_usd, from_nanos, to_nanos
from relay_domain.results import ResultStatus, TaskResult
from relay_gateway.admission import AttemptBinding
from relay_gateway.pricing import PriceCatalog, UnknownModelError
from relay_gateway.serve import FundsRefusal, Limits, Serving, Spent
from relay_store.evidence import PROVISIONAL_DETAIL, EvidenceStore, evidence_stem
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
MAX_SUBJECT = 200
MAX_TEXT = 300
MAX_ERRORS = 5
USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
CREDENTIAL_GRACE = timedelta(minutes=1)
INTERRUPT_DRAIN_SECONDS = 3.0
PROVISIONAL_SECONDS = 2.0
LOG = logging.getLogger("relay_worker")


class RouteError(Exception):
    pass


def check_route(catalog: PriceCatalog, policy: str, route: Route) -> None:
    """Refuse a route whose model the catalog does not price or whose effort the model lacks."""
    try:
        efforts = catalog.price(route.model).efforts or EFFORTS
    except UnknownModelError as error:
        raise RouteError(f"{policy}: {error}") from error
    if route.effort not in efforts:
        raise RouteError(f"{policy}: {route.model} has no effort {route.effort}")


def _unreadable(path: Path, reason: str) -> WorkerCrashError:
    return WorkerCrashError(f"the agent's {path.name} {reason}")


def read_untrusted(path: Path, limit: int) -> bytes:
    """Read a regular file the sandboxed process wrote, never following a link, up to `limit`."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise _unreadable(path, "is missing") from None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise _unreadable(path, "is not a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(limit + 1)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise _unreadable(path, f"is larger than {limit} bytes")
    return data


def clean_text(value: object, cap: int = MAX_TEXT) -> str | None:
    """A short string without control or format characters, or None for anything else."""
    if not isinstance(value, str):
        return None
    return "".join(c for c in value if unicodedata.category(c) not in ("Cc", "Cf"))[:cap]


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _cost(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _session(out: Path) -> SessionFile | None:
    """Named numbers and short strings from session.json; nothing else is kept."""
    try:
        data = load_json(read_untrusted(out / "session.json", MAX_SESSION_BYTES).decode("utf-8"))
    except (WorkerCrashError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    counts = {key: _count(usage.get(key)) for key in USAGE_KEYS} if isinstance(usage, dict) else {}
    errors = data.get("errors")
    return SessionFile(
        subtype=clean_text(data.get("subtype"), 80),
        stop_reason=clean_text(data.get("stop_reason"), 80),
        turns=_count(data.get("turns")),
        total_cost_usd=_cost(data.get("total_cost_usd")),
        usage={key: count for key, count in counts.items() if count is not None},
        errors=tuple(
            text
            for item in (errors[:MAX_ERRORS] if isinstance(errors, list) else ())
            if (text := clean_text(item)) is not None
        ),
    )


def _report(out: Path) -> Report:
    data = read_untrusted(out / "result.json", MAX_RESULT_BYTES)
    try:
        return Report.model_validate(load_json(data.decode("utf-8")))
    except (ValueError, RecursionError) as error:
        detail = str(error).splitlines()[0] if isinstance(error, ValidationError) else str(error)
        raise WorkerCrashError(f"the agent's result.json is invalid: {detail}") from error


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
    ) -> None:
        self._month = month
        self._sandbox = sandbox
        self._gateway = gateway
        self._commit = commit
        self._budget = budget
        self._timeout = execution.max_attempt_hours * 3600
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
        task = assignment.task
        route = self._routes.get(task.route_policy)
        if route is None:
            raise RouteError(f"no route for policy {task.route_policy}")
        binding = AttemptBinding(
            run_id=assignment.run_id,
            task_id=task.id,
            attempt_id=assignment.attempt_id,
            month=self._month or self._clock().strftime("%Y-%m"),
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
        stem = evidence_stem(self._evidence, assignment.run_id, task.id, assignment.attempt_id)
        stem.parent.mkdir(parents=True, exist_ok=True)
        for directory in (stem.parent, stem.parent.parent, stem.parent.parent.parent):
            _sync_directory(directory)
        facts: dict[str, Any] = {
            "outcome": "crashed",
            "detail": PROVISIONAL_DETAIL,
            "log": str(_beside(stem, ".log")),
            "month": binding.month,
            "drained": False,
            "held_nanos": limits.attempt,
            "held_usd": format_usd(from_nanos(limits.attempt)),
        }
        self._hand_off(
            assignment, self._write(assignment, route, stem, facts), facts, PROVISIONAL_SECONDS
        )
        token = self._gateway.issue(binding, limits, self._timeout_ttl())
        report: Report | None = None
        failure: Exception | None = None
        try:
            report = self._run(assignment, route, token, facts)
        except Exception as error:
            failure = error
            facts["detail"] = f"{type(error).__name__}: {error}"[:500]
        except BaseException:
            facts |= {"outcome": "interrupted", "detail": "the attempt was interrupted"}
            with _signals_held(redeliver=False):
                with suppress(Exception):
                    self._gateway.revoke(binding)
                with suppress(Exception):
                    self._settle(binding, facts, INTERRUPT_DRAIN_SECONDS)
                with suppress(Exception):
                    self._record(assignment, route, stem, facts)
            raise
        with _signals_held(redeliver=True):
            return self._finish(assignment, route, stem, binding, facts, report, failure)

    def _finish(
        self,
        assignment: Assignment,
        route: Route,
        stem: Path,
        binding: AttemptBinding,
        facts: dict[str, Any],
        report: Report | None,
        failure: Exception | None,
    ) -> TaskResult:
        """Revoke, read the books, and write the record. A signal that arrives meanwhile is
        raised once the record is written."""
        try:
            self._gateway.revoke(binding)
        except Exception as error:
            facts["detail"] = f"the credential was not revoked: {type(error).__name__}: {error}"
            self._record(assignment, route, stem, facts)
            raise error from failure
        refusal = self._settle(binding, facts)
        result: TaskResult | None = None
        if refusal is not None:
            result = _out_of_funds(refusal)
            earlier = f"; the attempt had also failed: {facts['detail']}" if failure else ""
            facts |= {"outcome": "blocked", "detail": result.summary + earlier, "commit": None}
        elif report is not None:
            try:
                result = self._conclude(assignment, report, facts)
            except Exception as error:
                failure = error
                facts["detail"] = f"{type(error).__name__}: {error}"[:500]
        self._record(assignment, route, stem, facts)
        if result is None:
            raise failure or RuntimeError("the attempt produced no result")
        return result

    def _timeout_ttl(self) -> timedelta:
        return timedelta(seconds=self._timeout) + CREDENTIAL_GRACE

    def _run(
        self, assignment: Assignment, route: Route, token: str, facts: dict[str, Any]
    ) -> Report:
        task = assignment.task
        with tempfile.TemporaryDirectory(prefix="relay-worker-") as scratch:
            inbox, out = Path(scratch, "in"), Path(scratch, "out")
            inbox.mkdir()
            out.mkdir()
            description = AssignmentFile(
                task_id=task.id,
                kind=task.kind.value,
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
            sandbox = (
                self._sandbox.get(task.environment)
                if isinstance(self._sandbox, Sandboxes)
                else self._sandbox
            )
            status = sandbox.run(
                ["python", f"{IN_DIR}/agent_main.py"],
                assignment.tree,
                env={"RELAY_ATTEMPT_TOKEN": token},
                files={"agent_main.py": AGENT_MAIN, "assignment.json": inbox / "assignment.json"},
                out=out,
                gateway_port=self._gateway.port,
                timeout_seconds=self._timeout,
                log=Path(facts["log"]),
            )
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
                }
            if status is None:
                raise WorkerCrashError(f"the agent was killed after {self._timeout} seconds")
            if status != 0:
                why = f": {'; '.join(session.errors)}" if session and session.errors else ""
                raise WorkerCrashError(f"the agent exited with status {status}{why}")
            return _report(out)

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
        evidence = Evidence(
            run_id=assignment.run_id,
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            number=assignment.number,
            model=route.model,
            effort=route.effort,
            max_output_tokens=route.max_output_tokens,
            max_turns=route.max_turns,
            **{**facts, "log": self._logged(facts)},
        )
        text = json.dumps(evidence.model_dump(mode="json"), indent=2) + "\n"
        data = text.encode()
        target = _beside(stem, ".json")
        scratch = _beside(stem, ".json.tmp")
        try:
            with scratch.open("w", encoding="utf-8") as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(scratch, target)
            _sync_directory(target.parent)
        except BaseException:
            with suppress(OSError):
                scratch.unlink()
            raise
        return data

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
            log.write(f"relay-worker: {message}\n")


@contextmanager
def _signals_held(*, redeliver: bool) -> Iterator[None]:
    """Hold Ctrl-C and SIGTERM while an attempt's record is written.

    With `redeliver`, a signal that arrived is raised as KeyboardInterrupt once the block has
    finished without an error of its own. Handlers can only be changed from the main thread;
    elsewhere nothing is held.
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
            signal.signal(name, handler)
    if redeliver and arrived:
        raise KeyboardInterrupt


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _beside(stem: Path, suffix: str) -> Path:
    return stem.parent / f"{stem.name}{suffix}"


def _out_of_funds(refusal: FundsRefusal) -> TaskResult:
    limit = format_usd(from_nanos(refusal.limit))
    return TaskResult(
        status=ResultStatus.BLOCKED,
        summary=f"the model budget ran out: {refusal.scope} has a limit of {limit} USD",
        candidate_commit=None,
        artifacts=(),
        checks_claimed=(),
        uncertainties=(),
        proposed_decisions=(),
        next_context="",
    )
