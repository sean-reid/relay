"""What finished tasks of past runs cost, read from the store a review would submit to."""

from collections import defaultdict

from relay_domain.escalation import FINISHED
from relay_domain.estimate import SpentHistory, SpentRow
from relay_domain.money import from_nanos
from relay_domain.tasks import attempt_route_policy
from relay_store.errors import DamagedRecordError, UnknownRunError
from relay_store.evidence import EvidenceStore
from relay_store.inputs import Inputs
from relay_store.records import Records
from relay_store.report import attempt_evidence
from relay_store.summary import nanos_of

RUNS_READ_MAX = 100


def run_rows(
    records: Records, inputs: Inputs, evidence: EvidenceStore, run_id: str
) -> list[SpentRow]:
    """One row per finished task and route policy that left evidence, with the settled spend of
    the attempts it ran there. A run whose records do not load gives none."""
    try:
        run = records.run(run_id)
        manifest = inputs.manifest(run.input_revision)
        held = {task.task_id: task for task in records.tasks(run_id)}
        attempts = records.attempts_by_task(run_id, [task.id for task in manifest.tasks])
    except (DamagedRecordError, UnknownRunError, ValueError):
        return []
    left = attempt_evidence(evidence, run_id)
    rows: list[SpentRow] = []
    for task in manifest.tasks:
        record = held.get(task.id)
        if record is None or record.state not in FINISHED:
            continue
        spent: dict[str, int] = defaultdict(int)
        for attempt in attempts[task.id]:
            found = left.get((attempt.task_id, attempt.attempt_id))
            if found is not None:
                spent[attempt_route_policy(attempt, task.route_policy)] += nanos_of(found)
        rows += [
            SpentRow(
                run_id=run_id,
                task_id=task.id,
                kind=task.kind,
                route_policy=policy,
                spent_usd=from_nanos(nanos),
            )
            for policy, nanos in spent.items()
        ]
    return rows


def spent_history(
    records: Records, inputs: Inputs, evidence: EvidenceStore, runs: int = RUNS_READ_MAX
) -> SpentHistory:
    """The rows of the newest `runs` runs."""
    page = records.runs(min(runs, RUNS_READ_MAX), None)
    items = [row for run in page.runs for row in run_rows(records, inputs, evidence, run.run_id)]
    return SpentHistory(runs_read=len(page.runs), items=tuple(items))
