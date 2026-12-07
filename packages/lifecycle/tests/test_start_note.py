"""The start record's own limits: apart from the dashboard's, and given up when time is short."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import relay_lifecycle.handler as handler
from relay_domain.start_request import START_LATE
from relay_lifecycle.decide import RUNNING_FOR
from relay_store.errors import StoreUnavailableError

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def test_the_hung_machine_limit_and_the_late_limit_are_the_same_today() -> None:
    assert RUNNING_FOR == START_LATE == timedelta(minutes=20)


class Lifecycle:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.written: list[datetime] = []

    def start_requested(self, at: datetime) -> None:
        if self.error is not None:
            raise self.error
        self.written.append(at)


def note(monkeypatch: pytest.MonkeyPatch, left: float | None, lifecycle: Lifecycle) -> None:
    monkeypatch.setattr(handler, "remaining", lambda: left)
    store: Any = SimpleNamespace(lifecycle=lifecycle)
    handler._note_start(store, NOW)


def test_a_start_is_recorded_with_a_second_to_spare_and_not_with_less(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    short = Lifecycle()
    note(monkeypatch, handler.HOLD_BACK_SECONDS + 0.99, short)
    assert short.written == []
    enough = Lifecycle()
    note(monkeypatch, handler.HOLD_BACK_SECONDS + 1.0, enough)
    assert enough.written == [NOW]
    unbudgeted = Lifecycle()
    note(monkeypatch, None, unbudgeted)
    assert unbudgeted.written == [NOW]


def test_a_failed_record_raises_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = Lifecycle(StoreUnavailableError("not confirmed"))
    note(monkeypatch, handler.HOLD_BACK_SECONDS + 5, broken)
    assert broken.written == []
