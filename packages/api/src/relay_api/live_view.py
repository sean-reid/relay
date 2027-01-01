"""What the running attempts of a run are doing, as the run page shows it."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from relay_domain.money import format_usd, from_nanos
from relay_domain.progress import UNDER_WAY, LiveStatus, LiveStep
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState, is_terminal
from relay_domain.summary import RunSummary
from relay_store.records import Records

# One page of the list reads live records for this many runs at most, the newest first.
LIVE_RUNS = 10
# The task states in which an attempt can be under way: a worker's, a reviewer's or a planner's.
BUSY_TASKS = (TaskState.RUNNING, TaskState.VERIFYING, TaskState.SPLITTING)


def live_view(data: dict[str, Any], held: Iterable[LiveStatus]) -> list[dict[str, Any]]:
    """One entry for each task whose latest attempt is running and has said something, `stale`
    when it has been silent too long."""
    if is_terminal(RunState(data["run"]["state"])):
        return []
    running = {
        task["id"]: task["attempts"][-1]["number"]
        for task in data["tasks"]
        if task["attempts"] and task["attempts"][-1]["state"] in UNDER_WAY
    }
    now = datetime.now(UTC)
    return [
        {
            # A worker that says neither leaves both keys out.
            **status.model_dump(
                mode="json",
                exclude={"schema_version", "run_id", "spent_nanos"}
                | ({"diff"} if status.diff is None else set())
                | (set() if status.calls else {"calls"}),
            ),
            "spent_usd": format_usd(from_nanos(status.spent_nanos)),
            "stale": status.stale(now),
        }
        for status in held
        if status.step is not LiveStep.FINISHED and running.get(status.task_id) == status.attempt
    ]


def listed_live(
    records: Records, runs: Sequence[RunRecord], summaries: Mapping[str, RunSummary]
) -> dict[str, dict[str, Any]]:
    """What the running attempts of each run with a task under way have spent, `stale` when one
    of those figures has stopped being updated. `runs` is newest first."""
    busy = [
        run.run_id
        for run in runs
        if not is_terminal(run.state)
        and (summary := summaries.get(run.run_id)) is not None
        and any(summary.tasks[state] for state in BUSY_TASKS)
    ]
    now = datetime.now(UTC)
    return {
        run_id: {
            "spent_usd": format_usd(from_nanos(sum(status.spent_nanos for status in found))),
            "stale": any(
                status.step is not LiveStep.FINISHED and status.stale(now) for status in found
            ),
        }
        for run_id, found in records.live_under_way(busy[:LIVE_RUNS]).items()
    }
