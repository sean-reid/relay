from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.states import TaskState
from relay_domain.summary import RunSummary

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def _data(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": "run-0001",
        "tasks": {state.value: 0 for state in TaskState},
        "attempts": 0,
        "settled_usd": "0.00",
        "blocker": None,
        "updated_at": T0,
    }
    return data | changes


def test_a_summary_round_trips_with_money_as_a_string() -> None:
    summary = RunSummary.model_validate(_data(settled_usd="0.0792", blocker="parse is blocked"))
    assert summary.settled_usd == Decimal("0.0792")
    dumped = summary.model_dump(mode="json")
    assert dumped["settled_usd"] == "0.0792"
    assert dumped["tasks"]["accepted"] == 0
    assert RunSummary.model_validate_json(summary.model_dump_json()) == summary


def test_every_task_state_is_counted() -> None:
    tasks = {state.value: 0 for state in TaskState}
    del tasks["blocked"]
    with pytest.raises(ValidationError, match="every task state"):
        RunSummary.model_validate(_data(tasks=tasks))


@pytest.mark.parametrize("bad", [{"attempts": -1}, {"settled_usd": 0.5}, {"extra": 1}])
def test_a_summary_refuses_what_is_out_of_range(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RunSummary.model_validate(_data(**bad))
