"""The summary of a run, built from its task records, attempt records, and settled evidence."""

from collections import Counter
from decimal import Decimal

from relay_domain.events import EntityKind
from relay_domain.money import ceil_nanos, from_nanos
from relay_domain.states import RunState, TaskState
from relay_domain.summary import RunSummary
from relay_domain.tasks import TaskRecord
from relay_store.evidence import EvidenceStore
from relay_store.records import Records
from relay_store.report import attempt_evidence

REASON_LIMIT = 240
WAITING: dict[RunState, str] = {
    RunState.PUBLISHING: "Ready to publish; it waits for you to open the pull request.",
    RunState.PAUSED: "Paused; it waits for you to resume it.",
    RunState.NEEDS_INPUT: "It waits for an answer from you.",
}
_STUCK = (TaskState.BLOCKED, TaskState.FAILED)


def summarise(records: Records, evidence: EvidenceStore, run_id: str) -> RunSummary:
    """The run's task counts, attempts, settled spend, and what holds it up, as of now.

    Evidence that cannot be read right now raises, so a total never goes out with spend missing.
    Only evidence of an attempt the run has a record of counts, as in the run's report.
    """
    run = records.run(run_id)
    tasks = records.tasks(run_id)
    attempts = [attempt for task in tasks for attempt in records.attempts(run_id, task.task_id)]
    held = attempt_evidence(evidence, run_id)
    nanos = sum(
        ceil_nanos(Decimal(cost))
        for attempt in attempts
        if (cost := held.get((attempt.task_id, attempt.attempt_id), {}).get("ledger_usd"))
    )
    counts = Counter(task.state for task in tasks)
    stamps = [run.updated_at, *(task.updated_at for task in tasks)]
    stamps.extend(attempt.updated_at for attempt in attempts)
    return RunSummary(
        schema_version="1.0",
        run_id=run_id,
        tasks={state: counts[state] for state in TaskState},
        attempts=sum(task.attempts for task in tasks),
        settled_usd=from_nanos(nanos),
        blocker=_blocker(records, run.state, run_id, tasks),
        updated_at=max(stamps),
    )


def refresh(records: Records, evidence: EvidenceStore, run_id: str) -> str | None:
    """Save a fresh summary of the run. None when it was saved, else why it was not; never raises.

    A summary that was not saved leaves the last one in place, and the next save repairs it.
    """
    try:
        records.save_summary(summarise(records, evidence, run_id))
    except Exception as error:
        return str(error) or type(error).__name__
    return None


def _blocker(
    records: Records, state: RunState, run_id: str, tasks: tuple[TaskRecord, ...]
) -> str | None:
    stuck = [task for task in tasks if task.state in _STUCK]
    if stuck:
        names = ", ".join(task.task_id for task in stuck)
        latest = max(stuck, key=lambda task: task.updated_at)
        verbs = " and ".join(sorted({task.state.value for task in stuck}))
        reason = _plain(latest.blocker)
        return f"{names} {verbs}" + (f", latest reason: {reason}" if reason else "")
    if state in WAITING:
        return WAITING[state]
    if state in (RunState.FAILED, RunState.INCOMPLETE):
        moves = [
            event
            for event in records.events(run_id)
            if event.entity is EntityKind.RUN and event.new_state == state.value
        ]
        reason = _plain(moves[-1].rationale) if moves else ""
        return reason or None
    return None


def _plain(text: str) -> str:
    one = " ".join(text.split())
    return one if len(one) <= REASON_LIMIT else one[: REASON_LIMIT - 3].rstrip() + "..."
