"""The model side of `relay-controller vet --try-proofs`: each attempt is an agent session in the
task's container behind the metering gateway, on the cheapest route, with a spend limit and a
turn limit of its own."""

import contextlib
import json
import tempfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from relay_controller.container import SandboxError, bind_address
from relay_controller.environments import Sandboxes
from relay_controller.scripted import WorkerCrashError
from relay_controller.vet_attack import CannotTryError, Tried, attach
from relay_controller.worker import Assignment
from relay_domain.manifest import Budget, Execution
from relay_domain.money import from_nanos
from relay_domain.results import ResultStatus
from relay_domain.routes import DEFAULT_ROUTES, SMALL_CODE
from relay_gateway.serve import serving
from relay_store.evidence import evidence_stem
from relay_worker.models import Route
from relay_worker.run import RefusedError, refuse_unless_configured
from relay_worker.sdk_worker import RouteError, SdkWorker


def _evidence(stem: Path) -> dict[str, object]:
    try:
        found = json.loads(stem.with_name(f"{stem.name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _spent(facts: dict[str, object]) -> tuple[Decimal, bool]:
    """What the attempt cost and whether that is a guess: an attempt that ended before its spend
    was settled is counted at the limit it held."""
    for key, guess in (("ledger_nanos", False), ("held_nanos", True)):
        nanos = facts.get(key)
        if isinstance(nanos, int) and nanos >= 0:
            return from_nanos(nanos), guess
    return Decimal("0"), False


def _turns(facts: dict[str, object]) -> int:
    for key in ("turns", "requests"):
        found = facts.get(key)
        if isinstance(found, int) and found > 0:
            return found
    return 0


@contextlib.contextmanager
def attempter(
    commit: Callable[[Path, str], str],
    sandboxes: Sandboxes,
    execution: Execution,
    *,
    spend_usd: Decimal,
    turns: int,
    attempts: int,
    api_base: str | None = None,
) -> Iterator[Callable[[Assignment], Tried]]:
    """A function that runs one attempt on the cheapest route and reports how it ended, valid
    inside the block. `attempts` is how many it will be asked for, which bounds the month.
    Raises CannotTryError unless the provider key is set and the endpoint is acceptable."""
    route: Route = DEFAULT_ROUTES[SMALL_CODE].model_copy(update={"max_turns": turns})
    routes = {SMALL_CODE: route}
    try:
        refuse_unless_configured(routes, api_base)
    except (RefusedError, RouteError) as error:
        raise CannotTryError(str(error)) from error
    budget = Budget(
        total_usd=spend_usd,
        model_usd=spend_usd,
        compute_usd=Decimal("0"),
        other_usd=Decimal("0"),
        verification_model_reserve_usd=Decimal("0"),
    )
    with (
        tempfile.TemporaryDirectory(prefix="relay-attempts-") as scratch,
        serving(host=bind_address(), api_base=api_base) as gateway,
    ):
        evidence = Path(scratch)
        try:
            worker = SdkWorker(
                sandboxes,
                gateway,
                commit,
                budget=budget,
                execution=execution,
                month_limit_usd=spend_usd * attempts,
                evidence_dir=evidence,
                routes=routes,
                month=datetime.now(UTC).strftime("%Y-%m"),
            )
        except RouteError as error:
            raise CannotTryError(str(error)) from error

        def attempt(assignment: Assignment) -> Tried:
            stem = evidence_stem(
                evidence, assignment.run_id, assignment.task.id, assignment.attempt_id
            )
            handed = None
            detail = ""
            try:
                result = worker.work(assignment)
            except (WorkerCrashError, RouteError, SandboxError) as error:
                detail = f"{type(error).__name__}: {error}"
            except BaseException as error:
                spent, estimated = _spent(_evidence(stem))
                attach(error, Tried(None, _turns(_evidence(stem)), spent, "interrupted", estimated))
                raise
            else:
                if result.status is ResultStatus.CANDIDATE and result.candidate_commit:
                    handed = result.candidate_commit
                else:
                    detail = result.summary
            facts = _evidence(stem)
            spent, estimated = _spent(facts)
            return Tried(handed, _turns(facts), spent, detail, estimated)

        yield attempt
