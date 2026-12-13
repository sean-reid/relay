"""What finished tasks of past runs cost, read from the store a review would submit to."""

from collections.abc import Callable

from relay_domain.estimate import SpentHistory, SpentRow
from relay_domain.manifest import RunManifest
from relay_domain.money import from_nanos
from relay_domain.states import TaskState
from relay_store.budget import remaining
from relay_store.errors import StoreError
from relay_store.evidence import EvidenceStore
from relay_store.inputs import Inputs
from relay_store.plans import every_task, plans_of
from relay_store.records import Records
from relay_store.report import attempt_evidence
from relay_store.summary import nanos_of

RUNS_READ_MAX = 100
COUNTED = (TaskState.ACCEPTED, TaskState.FAILED)
Manifests = dict[str, RunManifest]
Each = Callable[[Callable[[str], list[SpentRow] | None], list[str]], list[list[SpentRow] | None]]


def run_rows(
    records: Records,
    inputs: Inputs,
    evidence: EvidenceStore,
    run_id: str,
    manifests: Manifests | None = None,
) -> list[SpentRow] | None:
    """One row per accepted or failed task of the run that left a readable cost, with its settled
    spend over every attempt on every tier, filed under the policy the manifest gave it.

    None when the run could not be read, or when the request's time budget is spent.
    `manifests` holds the manifests already read, by input revision.
    """
    left = remaining()
    if left is not None and left <= 0:
        return None
    manifests = {} if manifests is None else manifests
    try:
        run = records.run(run_id)
        manifest = manifests.get(run.input_revision)
        if manifest is None:
            manifest = manifests[run.input_revision] = inputs.manifest(run.input_revision)
        held = {task.task_id: task for task in records.tasks(run_id)}
        every = every_task(manifest, plans_of(manifest, records, run_id))
        attempts = records.attempts_by_task(run_id, [task.id for task in every])
        left_over = attempt_evidence(evidence, run_id)
    except (StoreError, ValueError):
        return None
    rows: list[SpentRow] = []
    for task in every:
        record = held.get(task.id)
        if record is None or record.state not in COUNTED:
            continue
        costs = [
            found
            for attempt in attempts[task.id]
            if (found := left_over.get((attempt.task_id, attempt.attempt_id))) is not None
            and found.get("ledger_usd") is not None
        ]
        if costs:
            rows.append(
                SpentRow(
                    run_id=run_id,
                    task_id=task.id,
                    kind=task.kind,
                    route_policy=task.route_policy,
                    spent_usd=from_nanos(sum(nanos_of(found) for found in costs)),
                )
            )
    return rows


def _in_turn(
    work: Callable[[str], list[SpentRow] | None], run_ids: list[str]
) -> list[list[SpentRow] | None]:
    return [work(run_id) for run_id in run_ids]


def spent_history(
    records: Records,
    inputs: Inputs,
    evidence: EvidenceStore,
    runs: int = RUNS_READ_MAX,
    each: Each = _in_turn,
) -> SpentHistory:
    """The rows of the newest `runs` runs that could be read, and how many that was.

    `each` applies a reader to the run ids; a caller that can read several at once passes its own.
    The reads stop when the request's time budget is spent.
    """
    page = records.runs(min(runs, RUNS_READ_MAX), None)
    manifests: Manifests = {}

    def one(run_id: str) -> list[SpentRow] | None:
        return run_rows(records, inputs, evidence, run_id, manifests)

    found = [rows for rows in each(one, [run.run_id for run in page.runs]) if rows is not None]
    return SpentHistory(runs_read=len(found), items=tuple(row for rows in found for row in rows))
