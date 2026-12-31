from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.progress import STALE_AFTER, LiveStatus, LiveStep

AT = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
FIELDS: dict[str, Any] = {
    "schema_version": "1.0",
    "run_id": "run-0001",
    "task_id": "api",
    "attempt": 2,
    "step": LiveStep.WORKING,
    "started_at": AT,
    "at": AT,
    "last_request_at": AT,
    "calling": True,
    "requests": 3,
    "spent_nanos": 420_000_000,
}


def test_a_status_reads_back_as_written() -> None:
    status = LiveStatus(**FIELDS)
    assert LiveStatus.model_validate_json(status.model_dump_json()) == status


def test_a_key_a_newer_worker_adds_is_skipped() -> None:
    assert LiveStatus.model_validate({**FIELDS, "newer": 1}) == LiveStatus(**FIELDS)


@pytest.mark.parametrize(("name", "value"), [("step", "editing src/a.py"), ("task_id", "a b")])
def test_no_field_takes_free_text(name: str, value: str) -> None:
    with pytest.raises(ValidationError):
        LiveStatus.model_validate({**FIELDS, name: value})


def test_a_status_is_stale_only_past_the_bound() -> None:
    status = LiveStatus(**FIELDS)
    assert not status.stale(AT + STALE_AFTER)
    assert status.stale(AT + STALE_AFTER + timedelta(seconds=1))
