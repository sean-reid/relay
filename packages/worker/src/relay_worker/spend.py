"""What a store has already spent, read from evidence files and counted into a new gateway."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from relay_domain.money import format_usd, from_nanos
from relay_gateway.admission import month_scope, run_scope, task_scope
from relay_gateway.serve import Serving
from relay_store.evidence import store_evidence
from relay_store.scratch import Scratch
from relay_worker.models import Evidence
from relay_worker.sdk_worker import PROVISIONAL_DETAIL


class DamagedEvidenceError(Exception):
    """Evidence files that cannot be read leave the spend of their attempts unknown."""

    def __init__(self, paths: list[Path]) -> None:
        self.paths = paths
        super().__init__(
            "these evidence files cannot be read, so the spend they record is unknown: "
            + ", ".join(str(path) for path in paths)
            + "; fix or remove them, or pass --ignore-damaged-evidence to start without "
            "counting them"
        )


@dataclass(frozen=True)
class Spend:
    """Nanodollars already spent, per scope, as the store's evidence records them."""

    run_id: str
    month: str
    month_nanos: int
    run_nanos: int
    task_nanos: dict[str, int]

    def seed(self, gateway: Serving) -> None:
        gateway.seed(month_scope(self.month), self.month_nanos)
        gateway.seed(run_scope(self.run_id), self.run_nanos)
        for task_id, nanos in self.task_nanos.items():
            gateway.seed(task_scope(self.run_id, task_id), nanos)


def prior_spend(
    scratch: Scratch,
    run_id: str,
    task_ids: Iterable[str],
    month: str,
    warn: Callable[[str], None],
    ignore_damaged: bool = False,
) -> Spend:
    """Add up what earlier invocations spent: each attempt's settled cost plus its held funds.

    The task and run scopes take this run's evidence; the month scope takes every run's
    evidence for `month`, and evidence with no month counts too. Unreadable files raise
    DamagedEvidenceError unless `ignore_damaged`, which warns and counts nothing for them.
    """
    month_total = run_total = 0
    tasks = dict.fromkeys(task_ids, 0)
    damaged: list[Path] = []
    for owner, path, data in store_evidence(scratch):
        try:
            item = Evidence.model_validate(data)
        except ValidationError:
            damaged.append(path)
            continue
        spent = item.ledger_nanos + item.held_nanos
        if item.detail == PROVISIONAL_DETAIL:
            warn(
                f"{path}: attempt {item.attempt_id} of task {item.task_id} did not finish, so "
                f"its whole limit of ${format_usd(from_nanos(item.held_nanos))} is counted"
            )
        if item.month is None:
            warn(f"evidence without a month counts toward {month}: {path}")
        if item.month in (None, month):
            month_total += spent
        if owner == run_id:
            run_total += spent
            tasks[item.task_id] = tasks.get(item.task_id, 0) + spent
    if damaged and not ignore_damaged:
        raise DamagedEvidenceError(damaged)
    for path in damaged:
        warn(f"the spend in this evidence file cannot be read and is not counted: {path}")
    return Spend(run_id, month, month_total, run_total, tasks)
