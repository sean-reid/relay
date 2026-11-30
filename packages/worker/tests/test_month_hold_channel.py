"""The month's hold, set by the worker's own MonthHold, reaches the owner's phone once."""

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import FUNDS_ONE_ATTEMPT, cycles, mid_machine, mid_submitter
from loop_harness import Machine
from recording_channel import RecordingChannel

from relay_controller.messages import Kind
from relay_store.local import LocalStore


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[Any, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


def test_the_month_hold_the_worker_sets_reaches_the_channel_once(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    submit = mid_submitter(tmp_path, store)
    submit("one")
    submit("two")
    channel = RecordingChannel()
    limit = Decimal(FUNDS_ONE_ATTEMPT)
    cycles(machine, 3, month_limit_usd=limit, channel=channel)
    cycles(machine, 20, month_limit_usd=limit, channel=channel)
    month = [m for m in channel.sent if m.kind is Kind.MONTH_LIMIT]
    assert [(m.key, m.link, m.urgent) for m in month] == [("month/2026-11", "/budget", True)]
