"""What the running attempts of a run are doing, as the run page shows it."""

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from relay_domain.money import format_usd, from_nanos
from relay_domain.progress import LiveStatus, LiveStep
from relay_domain.states import AttemptState, RunState, is_terminal

RUNNING = (AttemptState.CLAIMED.value, AttemptState.RUNNING.value)


def live_view(data: dict[str, Any], held: Iterable[LiveStatus]) -> list[dict[str, Any]]:
    """One entry for each task whose latest attempt is running and has said something, `stale`
    when it has been silent too long."""
    if is_terminal(RunState(data["run"]["state"])):
        return []
    running = {
        task["id"]: task["attempts"][-1]["number"]
        for task in data["tasks"]
        if task["attempts"] and task["attempts"][-1]["state"] in RUNNING
    }
    now = datetime.now(UTC)
    return [
        {
            **status.model_dump(mode="json", exclude={"schema_version", "run_id", "spent_nanos"}),
            "spent_usd": format_usd(from_nanos(status.spent_nanos)),
            "stale": status.stale(now),
        }
        for status in held
        if status.step is not LiveStep.FINISHED and running.get(status.task_id) == status.attempt
    ]
