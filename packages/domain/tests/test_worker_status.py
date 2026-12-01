import pytest
from pydantic import ValidationError

from relay_domain.worker_status import SleepReason, WorkerState, WorkerStatus


def test_a_state_takes_only_its_own_facts() -> None:
    with pytest.raises(ValidationError):
        WorkerStatus(state=WorkerState.NONE, reason=SleepReason.IDLE)
    with pytest.raises(ValidationError):
        WorkerStatus(state=WorkerState.SILENT)
    with pytest.raises(ValidationError):
        WorkerStatus(state=WorkerState.ASLEEP, since="2026-12-01T00:00:00Z")
    assert WorkerStatus(state=WorkerState.NONE).alert is None
