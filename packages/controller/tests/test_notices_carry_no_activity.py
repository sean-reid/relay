"""A phone notice never carries what a running attempt changed or did."""

from pathlib import Path

import pytest

PACKAGES = Path(__file__).parents[2]
# Every module that composes or sends a notice is in one of these.
SOURCES = (
    *sorted((PACKAGES / "controller/src").rglob("*.py")),
    *sorted((PACKAGES / "lifecycle/src").rglob("*.py")),
    *sorted((PACKAGES / "notify/src").rglob("*.py")),
    *sorted((PACKAGES / "domain/src").rglob("*notice*.py")),
    *sorted((PACKAGES / "domain/src").rglob("pushover.py")),
    *sorted((PACKAGES / "domain/src").rglob("ntfy.py")),
)
READERS = (
    "relay_domain.progress",
    "LiveStatus",
    "Diffstat",
    "ToolCall",
    "hints_and_live",
    "live_under_way",
    "records.live",
    "recent_calls",
)


@pytest.mark.parametrize("name", READERS)
def test_no_module_that_sends_notices_reads_the_live_record(name: str) -> None:
    assert len(SOURCES) > 100
    assert [str(path) for path in SOURCES if name in path.read_text("utf-8")] == []
