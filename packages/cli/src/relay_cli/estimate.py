"""Write `attachments/estimate.json` from what finished tasks of past runs cost."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from relay_cli.options import prepare_command
from relay_cli.scope import read_handoff
from relay_domain.estimate import (
    ESTIMATE_FILE,
    ESTIMATE_MAX_BYTES,
    MIN_HISTORY,
    EstimatedTask,
    EstimateRecord,
    SpentHistory,
    spread,
    tier_of,
)
from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest, TaskKind
from relay_store.attachment import write_attachment


@dataclass
class Estimated:
    problems: list[str] = field(default_factory=list)
    path: Path | None = None
    tasks: tuple[EstimatedTask, ...] = ()


def estimate_tasks(manifest: RunManifest, history: SpentHistory) -> tuple[EstimatedTask, ...]:
    """Each task beside the spend of past tasks of its tier and kind, when there are enough."""
    past: dict[tuple[str, TaskKind], list[Decimal]] = defaultdict(list)
    for row in history.items:
        past[tier_of(row.route_policy), row.kind].append(row.spent_usd)
    found = []
    for task in manifest.tasks:
        tier = tier_of(task.route_policy)
        spent = past[tier, task.kind]
        low = high = None
        if len(spent) >= MIN_HISTORY:
            low, high = (min(each, task.model_budget_usd) for each in spread(spent))
        found.append(
            EstimatedTask(
                id=task.id,
                kind=task.kind,
                tier=tier,
                budget_usd=task.model_budget_usd,
                history=len(spent),
                low_usd=low,
                high_usd=high,
            )
        )
    return tuple(found)


def estimate(directory: Path, history: SpentHistory, as_of: date) -> Estimated:
    """Write the estimate for the handoff in `directory`, read as it is now."""
    result = Estimated()
    manifest, acceptance, acceptance_sha256, result.problems = read_handoff(directory)
    if manifest is None or acceptance is None:
        return result
    result.tasks = estimate_tasks(manifest, history)
    record = EstimateRecord(
        schema_version="1.0",
        commit=manifest.source.commit,
        acceptance_sha256=acceptance_sha256,
        manifest_sha256=manifest_hash(manifest),
        min_history=MIN_HISTORY,
        runs_read=history.runs_read,
        as_of=as_of,
        tasks=result.tasks,
    )
    data = (record.model_dump_json(indent=2) + "\n").encode()
    if len(data) > ESTIMATE_MAX_BYTES:
        result.problems.append(f"the estimate is {len(data)} bytes, over {ESTIMATE_MAX_BYTES}")
        return result
    result.path = write_attachment(directory, ESTIMATE_FILE, data)
    return result


def next_step(directory: Path) -> str:
    return f"run {prepare_command(directory, None)} again so the bundle lists it"
