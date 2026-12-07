"""A step that runs for hours keeps the lifecycle beat fresh, through the host's beat timer and the
step's own limit; the hung-machine recovery reads that beat and stops a machine that lacks it."""

import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from relay_controller.heartbeat import Beacon
from relay_controller.heartbeat_limits import CARRY_FLOOR, UNREAD_ATTEMPT, UNREAD_VERIFICATION
from relay_domain.choice import Step
from relay_lifecycle.hung import BEAT_SILENT, silence
from relay_store.backend import Backend, file_backend
from relay_worker import lifecycle_main

HOST_UNITS = Path(__file__).resolve().parents[3] / "infra" / "worker"
BEGAN = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


def timer_seconds() -> int:
    """The interval the beat timer unit on the machine fires at."""
    found = re.search(
        r"^OnUnitActiveSec=(\d+)$", (HOST_UNITS / "relay-beat.timer").read_text(), re.M
    )
    assert found is not None
    return int(found.group(1))


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Backend:
    made = file_backend(tmp_path / "store")
    monkeypatch.setattr(lifecycle_main, "open_backend", lambda store: made)
    monkeypatch.setattr(lifecycle_main, "this_host", lambda: "mac")
    return made


def start_step(backend: Backend, limit: float) -> None:
    Beacon(
        backend.scratch.root,
        lambda: BEGAN,
        print,
        os.getpid(),
        host="mac",
        started_at=BEGAN,
        boot="boot-1",
    ).step(3, "carry run-1", Step.CARRY, "run-1", lambda: limit)


def tick(backend: Backend, seconds: float) -> bool:
    """One firing of the beat unit, `seconds` into the step; whether the beat is now that fresh."""
    said: list[str] = []
    now = BEGAN + timedelta(seconds=seconds)
    assert lifecycle_main.lifecycle_beat(None, lambda: now, said.append) == 0
    record = backend.lifecycle.read()
    return record is not None and record.beat is not None and record.beat.at == now


def test_the_beat_unit_fires_often_enough_for_the_silence_the_function_doubts() -> None:
    assert timer_seconds() * 2 < BEAT_SILENT.total_seconds()
    service = (HOST_UNITS / "relay-beat.service").read_text()
    assert "ExecStart=/data/relay/current/.venv/bin/relay-worker lifecycle beat" in service


@pytest.mark.parametrize(
    "limit", [CARRY_FLOOR, UNREAD_ATTEMPT + UNREAD_VERIFICATION], ids=["floor", "unread"]
)
def test_a_long_step_is_beaten_every_interval_until_its_limit(
    backend: Backend, limit: float
) -> None:
    every = timer_seconds()
    start_step(backend, limit)
    beaten = [tick(backend, k * every) for k in range(1, int(limit // every) + 1)]
    assert all(beaten)
    record = backend.lifecycle.read()
    assert record is not None
    assert record.beat is not None
    assert (record.beat.step, record.beat.cycle) == ("carry", 3)
    assert silence(BEGAN, record, record.beat.at + timedelta(seconds=every)) is None


def test_a_step_past_its_limit_stops_beating_and_the_function_then_doubts_the_machine(
    backend: Backend,
) -> None:
    every = timer_seconds()
    start_step(backend, CARRY_FLOOR)
    last = int(CARRY_FLOOR // every) * every
    assert tick(backend, last)
    assert not tick(backend, last + every)
    record = backend.lifecycle.read()
    assert record is not None
    assert record.beat is not None
    assert record.beat.at == BEGAN + timedelta(seconds=last)
    assert silence(BEGAN, record, record.beat.at + BEAT_SILENT - timedelta(seconds=1)) is None
    assert silence(BEGAN, record, record.beat.at + BEAT_SILENT) is not None
