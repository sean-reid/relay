from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.progress import (
    MAX_CALLS,
    MAX_PATHS,
    MAX_RECORD_BYTES,
    MAX_TEXT_BYTES,
    STALE_AFTER,
    CallKind,
    ChangedPath,
    Diffstat,
    LiveStatus,
    LiveStep,
    ToolCall,
)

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


def test_a_record_with_everything_at_its_bound_is_under_the_cap() -> None:
    # A quote is the character that grows most when written as JSON.
    longest = '"' * MAX_TEXT_BYTES
    most = 10**12
    status = LiveStatus(
        **{
            **FIELDS,
            "run_id": "0194f5a0-0000-7000-8000-000000000001",
            "task_id": "a" * 63,
            "attempt": most,
            "requests": most,
            "spent_nanos": 10**18,
            "diff": Diffstat(
                files=most,
                added=most,
                removed=most,
                paths=(ChangedPath(path=longest, added=most, removed=most),) * MAX_PATHS,
            ),
            "calls": (ToolCall(kind=CallKind.SEARCH, text=longest),) * MAX_CALLS,
        }
    )
    assert len(status.model_dump_json().encode()) <= MAX_RECORD_BYTES


@pytest.mark.parametrize("text", ["x" * (MAX_TEXT_BYTES + 1), "é" * 51, "a\nb", "a\x00"])
def test_a_text_over_its_bound_or_with_a_control_character_is_refused(text: str) -> None:
    with pytest.raises(ValidationError):
        ToolCall(kind=CallKind.RUN, text=text)
    with pytest.raises(ValidationError):
        ChangedPath(path=text, added=1, removed=1)


def test_more_calls_or_paths_than_the_bound_are_refused() -> None:
    call = ToolCall(kind=CallKind.RUN, text="ran ls")
    with pytest.raises(ValidationError):
        LiveStatus(**{**FIELDS, "calls": (call,) * (MAX_CALLS + 1)})
    path = ChangedPath(path="a", added=1, removed=1)
    with pytest.raises(ValidationError):
        Diffstat(files=9, added=9, removed=9, paths=(path,) * (MAX_PATHS + 1))


def test_a_key_a_newer_worker_adds_inside_the_activity_is_skipped() -> None:
    found = LiveStatus.model_validate(
        {
            **FIELDS,
            "diff": {"files": 1, "added": 1, "removed": 0, "newer": 1},
            "calls": [{"kind": "run", "text": "ran ls", "newer": 1}],
        }
    )
    assert found.calls == (ToolCall(kind=CallKind.RUN, text="ran ls"),)


def test_a_record_of_an_older_worker_has_no_activity() -> None:
    status = LiveStatus.model_validate_json(LiveStatus(**FIELDS).model_dump_json())
    assert (status.diff, status.calls) == (None, ())
