"""What a store has already spent, read from evidence files and counted into a new gateway."""

from collections import defaultdict
from collections.abc import Callable, Iterable

from pydantic import ValidationError

from relay_gateway.admission import month_scope, run_scope, task_scope
from relay_gateway.serve import Serving
from relay_store.evidence import store_evidence
from relay_store.local import LocalStore
from relay_worker.models import Evidence


def seed_spend(
    gateway: Serving,
    store: LocalStore,
    run_id: str,
    task_ids: Iterable[str],
    month: str,
    warn: Callable[[str], None],
) -> None:
    """Count into the gateway's ledger what earlier invocations spent.

    Each attempt's settled cost plus its held funds count. The task and run scopes take this
    run's evidence; the month scope takes every run's evidence for `month`. A file that
    cannot be read or does not match the evidence format is skipped with a warning.
    """
    month_total = run_total = 0
    tasks: defaultdict[str, int] = defaultdict(int)
    for owner, path, data in store_evidence(store):
        try:
            item = Evidence.model_validate(data)
        except ValidationError:
            warn(f"skipping evidence that cannot be read, so its spend is not counted: {path}")
            continue
        spent = item.ledger_nanos + item.held_nanos
        if item.month == month:
            month_total += spent
        if owner == run_id:
            run_total += spent
            tasks[item.task_id] += spent
    gateway.seed(month_scope(month), month_total)
    gateway.seed(run_scope(run_id), run_total)
    for task_id in task_ids:
        gateway.seed(task_scope(run_id, task_id), tasks[task_id])
