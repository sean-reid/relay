"""What run detail says of a live record, with and without what an older worker leaves out."""

from datetime import UTC, datetime
from typing import Any

from relay_api.live_view import live_view
from relay_domain.progress import (
    CallKind,
    ChangedPath,
    Diffstat,
    LiveStatus,
    LiveStep,
    ToolCall,
)

DATA: dict[str, Any] = {
    "run": {"state": "running"},
    "tasks": [{"id": "api", "attempts": [{"number": 1, "state": "running"}]}],
}


def status(**changes: Any) -> LiveStatus:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": "run-0001",
        "task_id": "api",
        "attempt": 1,
        "step": LiveStep.WORKING,
        "started_at": now,
        "at": now,
        "requests": 1,
        "spent_nanos": 0,
    }
    return LiveStatus(**fields | changes)


def test_a_diffstat_and_calls_are_answered() -> None:
    diff = Diffstat(
        files=1, added=2, removed=0, paths=(ChangedPath(path="a.py", added=2, removed=0),)
    )
    calls = (ToolCall(kind=CallKind.READ, text="read a.py"),)
    (entry,) = live_view(DATA, [status(diff=diff, calls=calls)])
    assert entry["diff"] == {
        "files": 1,
        "added": 2,
        "removed": 0,
        "paths": [{"path": "a.py", "added": 2, "removed": 0}],
    }
    assert entry["calls"] == [{"kind": "read", "text": "read a.py"}]


def test_a_record_without_them_leaves_both_keys_out() -> None:
    (entry,) = live_view(DATA, [status()])
    assert "diff" not in entry
    assert "calls" not in entry
