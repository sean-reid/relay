"""The heartbeat the loop writes before each step and before it sleeps, with its own limit."""

import json
import os
import socket
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from loop_support import START, Shop
from slice_support import OWNER

import relay_controller.heartbeat as heartbeat
from relay_controller.heartbeat import (
    BETWEEN_LIMIT,
    CARRY_MARGIN,
    CONTROL_LIMIT,
    IDLE_MARGIN,
    PUBLISH_LIMIT,
    REQUEST_LIMIT,
    Beacon,
)
from relay_controller.loop_state import write_atomically
from relay_controller.loop_steps import Step
from relay_domain.control import Wanted
from relay_domain.states import RunState


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every heartbeat the loop writes, in order; the writes still reach the file."""
    seen: list[dict[str, Any]] = []
    real = write_atomically

    def record(path: Path, text: str) -> None:
        real(path, text)
        seen.append(json.loads(text))

    monkeypatch.setattr(heartbeat, "write_atomically", record)
    return seen


def steps(writes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [beat for beat in writes if "step" in beat]


def test_a_carry_is_announced_before_it_starts_with_the_runs_attempt_limit(
    shop: Shop, writes: list[dict[str, Any]]
) -> None:
    run = shop.submit("one", lambda manifest: manifest["execution"].update(max_attempt_hours=5))
    shop.loop()
    (carry, *_) = steps(writes)
    assert carry == {
        "at": START.isoformat(),
        "cycle": 1,
        "host": socket.gethostname(),
        "last": f"carry {run}",
        "limit_seconds": 5 * 3600 + CARRY_MARGIN,
        "pid": os.getpid(),
        "run": run,
        "step": "carry",
        "step_started_at": START.isoformat(),
    }
    assert "step" not in writes[-1]
    assert writes[-1]["limit_seconds"] == BETWEEN_LIMIT
    assert writes[-1]["last"] == f"carry {run}"


def test_a_carry_limit_follows_the_manifests_attempt_hours(
    shop: Shop, writes: list[dict[str, Any]]
) -> None:
    shop.submit("one")
    shop.loop()
    assert steps(writes)[0]["limit_seconds"] == 1 * 3600 + CARRY_MARGIN


def test_a_control_step_is_announced_with_its_own_limit(
    shop: Shop, writes: list[dict[str, Any]]
) -> None:
    run = shop.submit("one")
    shop.backend.control.request(run, Wanted.PAUSED, OWNER, shop.wall())
    shop.loop()
    (control,) = steps(writes)
    assert (control["step"], control["run"]) == ("control", run)
    assert control["limit_seconds"] == CONTROL_LIMIT


def test_a_request_and_a_publish_are_announced_with_their_own_limits(
    shop: Shop, writes: list[dict[str, Any]]
) -> None:
    run = shop.submit("one")
    shop.until(lambda: shop.state(run) is RunState.COMPLETED_WITH_PR)
    limits = {beat["step"]: beat["limit_seconds"] for beat in steps(writes)}
    assert limits["request"] == REQUEST_LIMIT
    assert limits["publish"] == PUBLISH_LIMIT
    assert {beat["run"] for beat in steps(writes)} == {run}


def test_an_idle_loop_says_when_it_sleeps_until_and_allows_the_margin(
    shop: Shop, writes: list[dict[str, Any]]
) -> None:
    shop.cycles(2)
    idle = [beat for beat in writes if "sleeping_until" in beat]
    assert idle
    first = idle[0]
    assert first["sleeping_until"] == (START + timedelta(seconds=15)).isoformat()
    assert first["limit_seconds"] == 15 + IDLE_MARGIN
    assert "step" not in first
    assert first["cycle"] == 1


def test_a_write_that_fails_never_stops_the_loop(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = shop.submit("one")

    def refuse(path: Path, text: str) -> None:
        raise OSError("ghs_secret the disk is full")

    monkeypatch.setattr(heartbeat, "write_atomically", refuse)
    said: list[str] = []
    shop.until(lambda: shop.state(run) is RunState.COMPLETED_WITH_PR, say=said.append)
    assert "loop: the heartbeat was not written (OSError)" in said
    assert not any("ghs_secret" in line for line in said)
    assert not (shop.root / "loop" / "heartbeat.json").exists()


def test_a_manifest_that_cannot_be_read_gets_the_longest_attempt(tmp_path: Path) -> None:
    def broken() -> int:
        raise OSError("gone")

    beacon = Beacon(tmp_path, lambda: START, lambda line: None, 7, "box")
    beacon.step(3, "starting", Step.CARRY, "run-1", broken)
    beat = json.loads((tmp_path / "loop" / "heartbeat.json").read_text())
    assert beat["limit_seconds"] == 24 * 3600 + CARRY_MARGIN
    assert beat["host"] == "box"
    assert beat["pid"] == 7
