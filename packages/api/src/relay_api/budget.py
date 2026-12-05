"""What the month has cost: a sum over the evidence store, the same records the worker's limits read."""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import ValidationError

from relay_api.deps import Services, Stores
from relay_api.pool import fan_out
from relay_domain.evidence import Evidence
from relay_domain.money import format_usd, from_nanos
from relay_domain.states import AttemptState
from relay_store.errors import StoreError, StoreUnavailableError, UnknownRunError
from relay_store.evidence import FAILED, UNAVAILABLE, reading

router = APIRouter()
Month = Annotated[str | None, Query(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")]


def current_month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def usd(nanos: int) -> str:
    return format_usd(from_nanos(nanos))


class _Sum:
    def __init__(self) -> None:
        self.settled = 0
        self.held = 0
        self.attempts = 0

    def add(self, item: Evidence) -> None:
        self.settled += item.ledger_nanos
        self.held += item.held_nanos
        self.attempts += 1

    def dump(self) -> dict[str, Any]:
        return {
            "settled_usd": usd(self.settled),
            "held_usd": usd(self.held),
            "attempts": self.attempts,
        }

    def order(self) -> tuple[int, int]:
        return (-self.settled, -self.held)


def counted(stores: Services, month: str, now: str) -> tuple[list[Evidence], int]:
    """The month's usable records and the number that could not be used.

    Evidence that could not be read right now raises, so a total never goes out with spend
    missing. A record with no month counts toward the current month only, as it does for the
    worker's limit.
    """
    items: list[Evidence] = []
    unusable = 0
    with reading(stores.evidence.read_every()) as every:
        for found in every:
            if found.data is None:
                if found.reason == UNAVAILABLE:
                    raise StoreUnavailableError("some evidence could not be read")
                if found.reason == FAILED:
                    raise StoreError("some evidence could not be read")
                unusable += 1
                continue
            try:
                item = Evidence.model_validate(found.data)
            except ValidationError:
                unusable += 1
                continue
            if item.counts_toward(month, unstamped=month == now):
                items.append(item)
    return items, unusable


def _accepted(stores: Services, items: list[Evidence]) -> int:
    tasks: dict[str, set[str]] = defaultdict(set)
    for item in items:
        tasks[item.run_id].add(item.task_id)
    runs = sorted(tasks)
    found = fan_out(
        lambda run_id: stores.records.attempts_by_task(run_id, sorted(tasks[run_id])), runs
    )
    taken = {
        (attempt.run_id, attempt.task_id, attempt.attempt_id)
        for by_task in found
        for attempts in by_task.values()
        for attempt in attempts
        if attempt.state is AttemptState.ACCEPTED
    }
    return sum((item.run_id, item.task_id, item.attempt_id) in taken for item in items)


def _project(stores: Services, run_id: str) -> str | None:
    try:
        return stores.records.run(run_id).project_id
    except UnknownRunError:
        return None


def _projects(stores: Services, run_ids: list[str]) -> list[str | None]:
    """The project of each run. Runs the batch read did not give are read alone, so a run that
    is missing is null and one that cannot be loaded fails as it does when read alone."""
    found = stores.records.runs_by_id(run_ids)
    missing = [run_id for run_id in run_ids if run_id not in found]
    alone = dict(
        zip(missing, fan_out(lambda run_id: _project(stores, run_id), missing), strict=True)
    )
    return [found[run_id].project_id if run_id in found else alone[run_id] for run_id in run_ids]


@router.get("/budget")
def get_budget(stores: Stores, month: Month = None) -> dict[str, Any]:
    now = current_month()
    wanted = month or now
    items, unusable = counted(stores, wanted, now)
    total = _Sum()
    models: dict[str, _Sum] = defaultdict(_Sum)
    runs: dict[str, _Sum] = defaultdict(_Sum)
    for item in items:
        for part in (total, models[item.model], runs[item.run_id]):
            part.add(item)
    ranked = sorted(runs.items(), key=lambda pair: (*pair[1].order(), pair[0]))
    projects = _projects(stores, [run_id for run_id, _ in ranked])
    return {
        "month": wanted,
        "limit_usd": stores.month_limit_usd,
        **total.dump(),
        "accepted": _accepted(stores, items),
        "by_model": [
            {"model": name, **part.dump()}
            for name, part in sorted(models.items(), key=lambda pair: (*pair[1].order(), pair[0]))
        ],
        "by_run": [
            {"run_id": run_id, "project_id": project, **part.dump()}
            for (run_id, part), project in zip(ranked, projects, strict=True)
        ],
        "unusable": unusable,
    }
