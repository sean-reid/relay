"""What a store has already spent, read from its evidence and counted into a new gateway."""

import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from relay_domain.money import format_usd, from_nanos
from relay_gateway.admission import escalated_scope, month_scope, pool_scope, run_scope, task_scope
from relay_gateway.serve import Serving
from relay_store.evidence import PROVISIONAL_DETAIL, EvidenceStore, Found, reading
from relay_worker.evidence_sync import Behind
from relay_worker.hold_lock import synchronized
from relay_worker.models import Evidence


class DamagedEvidenceError(Exception):
    """Evidence files that cannot be read leave the spend of their attempts unknown."""

    def __init__(self, paths: list[str]) -> None:
        self.paths = paths
        super().__init__(
            "these evidence files cannot be read, so the spend they record is unknown: "
            + ", ".join(paths)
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
    pool_nanos: int = 0
    escalated_nanos: dict[str, int] = field(default_factory=dict)

    def seed(self, gateway: Serving) -> None:
        gateway.seed(month_scope(self.month), self.month_nanos)
        gateway.seed(run_scope(self.run_id), self.run_nanos)
        for task_id, nanos in self.task_nanos.items():
            gateway.seed(task_scope(self.run_id, task_id), nanos)
        if self.pool_nanos:
            gateway.seed(pool_scope(self.run_id), self.pool_nanos)
        for task_id, nanos in self.escalated_nanos.items():
            gateway.seed(escalated_scope(self.run_id, task_id), nanos)


@dataclass
class Totals:
    """Nanodollars spent as evidence records them: each attempt's settled cost plus its held
    funds, per month, per run, and per task of a run. An escalated attempt counts toward its
    month, its run's pool, and its task's escalated budget, and toward no other run or task total."""

    months: dict[str, int] = field(default_factory=dict)
    runs: dict[str, int] = field(default_factory=dict)
    tasks: dict[tuple[str, str], int] = field(default_factory=dict)
    pools: dict[str, int] = field(default_factory=dict)
    escalated: dict[tuple[str, str], int] = field(default_factory=dict)

    def seed(self, gateway: Serving) -> None:
        """Count what the run and task scopes of every run in the totals have spent."""
        for run_id, nanos in self.runs.items():
            gateway.seed(run_scope(run_id), nanos)
        for (run_id, task_id), nanos in self.tasks.items():
            gateway.seed(task_scope(run_id, task_id), nanos)
        for run_id, nanos in self.pools.items():
            gateway.seed(pool_scope(run_id), nanos)
        for (run_id, task_id), nanos in self.escalated.items():
            gateway.seed(escalated_scope(run_id, task_id), nanos)


def tally(
    found: Iterable[Found],
    month: str,
    warn: Callable[[str], None],
    ignore_damaged: bool = False,
    behind: Behind | None = None,
) -> Totals:
    """Add up the evidence in `found`. Evidence with no month counts toward `month`.

    Unreadable evidence raises DamagedEvidenceError unless `ignore_damaged`, which warns and
    counts nothing for it. `behind` is what the upload of local evidence left: files that cannot
    be trusted are damaged in the same way, and files that are readable but unsent raise too,
    unless `ignore_damaged`, which counts them from the local copy in place of the store's
    object for that attempt.
    """
    behind = behind or Behind([], [])
    totals = Totals()
    damaged = [*behind.unusable, *(unsent.where for unsent in behind.unsent)]
    unsent_keys = {
        (unsent.run_id, unsent.data["task_id"], unsent.data["attempt_id"])
        for unsent in behind.unsent
        if unsent.data
    }

    def count(owner: str, path: str, data: dict[str, Any] | None) -> None:
        try:
            item = Evidence.model_validate(data)
        except ValidationError:
            damaged.append(path)
            return
        spent = item.spent_nanos
        if item.detail == PROVISIONAL_DETAIL:
            warn(
                f"{path}: attempt {item.attempt_id} of task {item.task_id} did not finish, so "
                f"its whole limit of ${format_usd(from_nanos(item.held_nanos))} is counted"
            )
        if item.month is None:
            warn(f"evidence without a month counts toward {month}: {path}")
        stamp = item.month or month
        totals.months[stamp] = totals.months.get(stamp, 0) + spent
        key = (owner, item.task_id)
        if item.escalated:
            totals.pools[owner] = totals.pools.get(owner, 0) + spent
            totals.escalated[key] = totals.escalated.get(key, 0) + spent
        else:
            totals.runs[owner] = totals.runs.get(owner, 0) + spent
            totals.tasks[key] = totals.tasks.get(key, 0) + spent

    with reading(found) as items:
        for owner, path, data, _ in items:
            keyed = (owner, (data or {}).get("task_id"), (data or {}).get("attempt_id"))
            if keyed not in unsent_keys:
                count(owner, path, data)
    if damaged and not ignore_damaged:
        raise DamagedEvidenceError(damaged)
    for path in behind.unusable:
        warn(f"the spend in this evidence file cannot be read and is not counted: {path}")
    for unsent in behind.unsent:
        warn(f"{unsent.where} is readable but was not uploaded; it is counted from the local copy")
        count(unsent.run_id, unsent.where, unsent.data)
    for path in damaged[len(behind.unusable) + len(behind.unsent) :]:
        warn(f"the spend in this evidence file cannot be read and is not counted: {path}")
    return totals


def prior_spend(
    evidence: EvidenceStore,
    run_id: str,
    task_ids: Iterable[str],
    month: str,
    warn: Callable[[str], None],
    ignore_damaged: bool = False,
    behind: Behind | None = None,
) -> Spend:
    """Add up what earlier invocations spent: each attempt's settled cost plus its held funds.

    The task and run scopes take this run's evidence; the month scope takes every run's
    evidence for `month`, and evidence with no month counts too. Unreadable evidence raises
    DamagedEvidenceError unless `ignore_damaged`, which warns and counts nothing for it.
    `behind` is what the upload of local evidence left: files that cannot be trusted are damaged
    in the same way, and files that are readable but unsent raise too, unless `ignore_damaged`,
    which counts them from the local copy in place of the store's object for that attempt.
    """
    totals = tally(evidence.read_every(), month, warn, ignore_damaged, behind)
    tasks = dict.fromkeys(task_ids, 0)
    tasks |= {task: nanos for (owner, task), nanos in totals.tasks.items() if owner == run_id}
    return Spend(
        run_id,
        month,
        totals.months.get(month, 0),
        totals.runs.get(run_id, 0),
        tasks,
        totals.pools.get(run_id, 0),
        {task: nanos for (owner, task), nanos in totals.escalated.items() if owner == run_id},
    )


class Seeding:
    """Seeds a long-lived gateway's scopes, each once, before this process first issues against it.

    Evidence counts the funds a live attempt holds as spent and the ledger's `seed` takes a
    maximum, so a scope with live reservations that was seeded again would count them twice.
    """

    def __init__(
        self,
        gateway: Serving,
        evidence: EvidenceStore,
        totals: Totals,
        month: str,
        warn: Callable[[str], None],
        ignore_damaged: bool,
    ) -> None:
        self._gateway = gateway
        self._evidence = evidence
        self._totals = totals
        self._month = month
        self._warn = warn
        self._ignore_damaged = ignore_damaged
        self._lock = threading.RLock()
        self._months: set[str] = set()
        self._runs = set(totals.runs) | set(totals.pools)
        self._seed_month(month)
        totals.seed(gateway)

    @synchronized
    def before_attempt(self, run_id: str, month: str) -> None:
        """Seed what this attempt will draw on that no attempt of this process has drawn on yet:
        `month`, and the run and its tasks when the run was not in the store's evidence at start."""
        self._seed_month(month)
        if run_id in self._runs:
            return
        found = tally(
            self._evidence.read_all(run_id), self._month, self._warn, self._ignore_damaged
        )
        found.seed(self._gateway)
        self._runs.add(run_id)

    @synchronized
    def month_spent(self, month: str) -> int:
        """What the ledger counts as spent in `month`, settled plus held, seeding the month first
        if no attempt has drawn on it yet."""
        self._seed_month(month)
        allowance = self._gateway.ledger.allowance(month_scope(month))
        return allowance.settled + allowance.reserved

    def month_settled(self, month: str) -> int:
        """What the ledger counts as settled in `month`, not counting what running attempts hold."""
        self._seed_month(month)
        return self._gateway.ledger.allowance(month_scope(month)).settled

    @synchronized
    def _seed_month(self, month: str) -> None:
        if month not in self._months:
            self._gateway.seed(month_scope(month), self._totals.months.get(month, 0))
            self._months.add(month)


def seed_store(
    gateway: Serving,
    evidence: EvidenceStore,
    month: str,
    warn: Callable[[str], None],
    ignore_damaged: bool = False,
    behind: Behind | None = None,
) -> Seeding:
    """Seed `gateway` from every run's evidence in one pass: the scope of `month`, which also
    counts evidence with no month, and every run and task scope found. The returned `Seeding`
    seeds the rest as attempts come to them."""
    totals = tally(evidence.read_every(), month, warn, ignore_damaged, behind)
    return Seeding(gateway, evidence, totals, month, warn, ignore_damaged)
