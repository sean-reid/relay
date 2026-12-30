"""The heartbeat the loop writes before each step and before it sleeps, with its own limit."""

import fcntl
import json
import os
import socket
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from lean_support import lean
from loop_support import START, Shop
from slice_support import OWNER, SLICE

import relay_controller.heartbeat as heartbeat
from relay_controller.environments import ENVIRONMENTS
from relay_controller.heartbeat import Beacon, short_host
from relay_controller.heartbeat_limits import (
    BETWEEN_LIMIT,
    CONTROL_LIMIT,
    HOLD_LIMIT,
    IDLE_MARGIN,
    MAX_LIMIT,
    PUBLISH_LIMIT,
    REQUEST_LIMIT,
    START_LIMIT,
    CarryLimits,
    carry_seconds,
    install_seconds,
    lean_cache_seconds,
)
from relay_controller.holds import Hold
from relay_controller.lean_cache import AUDIT_SECONDS, WARM_SECONDS
from relay_controller.loop_state import write_atomically
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.control import Wanted
from relay_domain.manifest import RunManifest
from relay_domain.runs import RunRecord
from relay_domain.states import RunState

HOUR = 3600
SHELL_BUILD = ENVIRONMENTS["shell@project"].build_seconds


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


def steps(writes: list[dict[str, Any]], name: str | None = None) -> list[dict[str, Any]]:
    return [beat for beat in writes if "step" in beat and name in (None, beat["step"])]


INSTALL = 180 + 900 + 120 + 900 + 3600.0


def slice_manifest(**execution: int) -> RunManifest:
    document = yaml.safe_load((SLICE / "run.yaml").read_text())
    document["execution"].update(execution)
    return RunManifest.model_validate(document)


def slice_acceptance(timeout: int | None = None) -> AcceptanceManifest:
    document = json.loads((SLICE / "acceptance.json").read_text())
    for check in document["checks"]:
        if timeout is not None:
            check["timeout_seconds"] = timeout
    return AcceptanceManifest.model_validate(document)


def test_a_carry_is_announced_before_it_starts_with_the_runs_attempt_limit(
    shop: Shop, writes: list[dict[str, Any]]
) -> None:
    run = shop.submit("one", lambda manifest: manifest["execution"].update(max_attempt_hours=5))
    shop.loop()
    (carry, *_) = steps(writes)
    assert carry == {
        "at": START.isoformat(),
        "cycle": 1,
        "host": short_host(socket.gethostname()),
        "last": f"carry {run}",
        "limit_seconds": 5 * HOUR + HOUR + INSTALL,
        "pid": os.getpid(),
        "run": run,
        "started_at": START.isoformat(),
        "step": "carry",
        "step_started_at": START.isoformat(),
    }
    assert "step" not in writes[-2]
    assert writes[-2]["limit_seconds"] == BETWEEN_LIMIT


def test_the_install_of_a_pythons_dependencies_is_part_of_its_carry_limit() -> None:
    manifest, acceptance = slice_manifest(), slice_acceptance()
    assert install_seconds(manifest, acceptance) == INSTALL > 0
    without = carry_seconds(manifest, acceptance) - INSTALL
    assert without == slice_manifest().execution.max_attempt_hours * HOUR + HOUR
    elsewhere = acceptance.model_copy(
        update={
            "checks": tuple(
                c.model_copy(update={"environment": "generic@1"}) for c in acceptance.checks
            )
        }
    )
    other = manifest.model_copy(
        update={
            "tasks": tuple(
                t.model_copy(update={"environment": "generic@1"}) for t in manifest.tasks
            )
        }
    )
    assert install_seconds(other, elsewhere) == 0


def test_the_checks_of_a_run_are_part_of_its_carry_limit() -> None:
    manifest = slice_manifest(max_attempt_hours=2)
    short = carry_seconds(manifest, slice_acceptance())
    assert short == 2 * HOUR + HOUR + INSTALL
    long = carry_seconds(manifest, slice_acceptance(timeout=2 * HOUR))
    assert long == 2 * HOUR + 2 * 3 * 2 * HOUR + SHELL_BUILD + INSTALL


def test_a_start_up_phase_is_announced_with_its_own_limit_before_any_cycle(
    tmp_path: Path, writes: list[dict[str, Any]]
) -> None:
    told: list[Any] = []
    Beacon(tmp_path, lambda: START, print, 4242, host="mac", observer=told.append).starting(
        "sweeping leftover containers"
    )
    (beat,) = writes
    assert (beat["step"], beat["cycle"], beat["limit_seconds"]) == ("start", 0, START_LIMIT)
    assert beat["last"] == "starting: sweeping leftover containers"
    assert beat["step_started_at"] == beat["at"]
    assert [each.step for each in told] == ["start"]


def test_a_carry_limit_is_never_more_than_48_hours() -> None:
    manifest = slice_manifest(max_attempt_hours=24)
    assert carry_seconds(manifest, slice_acceptance(timeout=6 * HOUR)) == MAX_LIMIT


class Inputs:
    def __init__(self, manifest: RunManifest | None, checks: Path | None) -> None:
        self.manifest_ = manifest
        self.checks = checks
        self.reads = 0

    def manifest(self, revision: str) -> RunManifest:
        self.reads += 1
        if self.manifest_ is None:
            raise OSError("gone")
        return self.manifest_

    def input_file(self, revision: str, path: str) -> Path:
        if self.checks is None:
            raise OSError("gone")
        return self.checks


def limits(inputs: Inputs) -> CarryLimits:
    return CarryLimits(inputs)  # type: ignore[arg-type]


def record(revision: str = "r1") -> Any:
    return SimpleNamespace(input_revision=revision)


def test_limits_come_from_the_manifest_and_its_checks_and_are_read_once_per_revision() -> None:
    inputs = Inputs(slice_manifest(max_attempt_hours=3), SLICE / "acceptance.json")
    carry = limits(inputs)
    assert carry.of(record()) == 3 * HOUR + HOUR + INSTALL
    assert carry.of(record()) == 3 * HOUR + HOUR + INSTALL
    assert inputs.reads == 1


def test_checks_that_cannot_be_read_add_three_hours_to_the_attempt() -> None:
    inputs = Inputs(slice_manifest(max_attempt_hours=3), None)
    assert limits(inputs).of(record()) == 3 * HOUR + 3 * HOUR


def test_a_manifest_that_cannot_be_read_gets_the_longest_attempt_and_three_hours() -> None:
    assert limits(Inputs(None, None)).of(record()) == 24 * HOUR + 3 * HOUR


def test_a_default_manifest_gives_a_carry_its_attempt_and_an_hour(
    shop: Shop, writes: list[dict[str, Any]]
) -> None:
    shop.submit("one")
    shop.loop()
    assert steps(writes)[0]["limit_seconds"] == 1 * HOUR + HOUR + INSTALL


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


def test_an_idle_cycle_writes_one_heartbeat_not_two(
    shop: Shop, writes: list[dict[str, Any]]
) -> None:
    shop.cycles(3)
    cycles = [beat["cycle"] for beat in writes]
    assert cycles[:3] == [1, 2, 3]
    assert [("sleeping_until" in beat) for beat in writes[:2]] == [True, True]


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


def test_the_hold_limit_covers_the_longest_image_build_and_half_an_hour() -> None:
    longest = max(env.build_seconds for env in ENVIRONMENTS.values())
    assert max(longest, 1800) + 30 * 60 == HOLD_LIMIT
    assert HOLD_LIMIT >= 3 * HOUR + 30 * 60


def test_a_hook_that_reads_the_file_while_it_runs_finds_a_hold_with_the_build_limit(
    shop: Shop, writes: list[dict[str, Any]]
) -> None:
    run = shop.submit("one")
    during: list[dict[str, Any]] = []

    def hook(record: RunRecord, now: datetime) -> Hold | None:
        during.append(json.loads((shop.root / "loop" / "heartbeat.json").read_text()))
        return None

    shop.loop(before_carry=hook)
    (seen,) = during
    assert seen["step"] == "hold"
    assert seen["run"] == run
    assert seen["limit_seconds"] == HOLD_LIMIT
    assert [beat["step"] for beat in steps(writes)][:2] == ["hold", "carry"]


def test_without_a_hook_no_hold_is_written(shop: Shop, writes: list[dict[str, Any]]) -> None:
    shop.submit("one")
    shop.loop()
    assert steps(writes, "hold") == []


def last_beat(shop: Shop) -> dict[str, Any]:
    beat: dict[str, Any] = json.loads((shop.root / "loop" / "heartbeat.json").read_text())
    return beat


def dying(error: type[BaseException]) -> Callable[[], bool]:
    """A stop flag that is false for two checks and then raises, as a loop that dies mid-way."""
    calls = [0]

    def stop() -> bool:
        calls[0] += 1
        if calls[0] > 2:
            raise error
        return False

    return stop


def test_a_single_cycle_ends_with_the_loop_marked_as_stopped_on_request(shop: Shop) -> None:
    run = shop.submit("one")
    shop.loop()
    beat = last_beat(shop)
    assert beat["stopped"] is True
    assert beat["last"] == f"carry {run}"
    assert "step" not in beat


def test_the_stop_flag_ends_the_loop_marked_as_stopped_on_request(shop: Shop) -> None:
    shop.cycles(2)
    assert last_beat(shop)["stopped"] is True


def test_a_stop_asked_for_during_the_sleep_ends_the_loop_marked_as_stopped(shop: Shop) -> None:
    calls = [0]

    def stop() -> bool:
        calls[0] += 1
        return calls[0] >= 2

    assert shop.loop(stop=stop, once=False) == 0
    assert last_beat(shop)["stopped"] is True


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_a_loop_that_dies_by_an_exception_or_an_interrupt_leaves_no_mark(
    shop: Shop, error: type[BaseException]
) -> None:
    with pytest.raises(error):
        shop.loop(stop=dying(error), once=False)
    beat = last_beat(shop)
    assert "stopped" not in beat
    assert beat["limit_seconds"] > 0


def test_a_loop_that_cannot_start_leaves_no_mark(shop: Shop) -> None:
    shop.loop()
    with shop.backend.scratch.loop_lock().open("ab") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        before = last_beat(shop)
        with pytest.raises(Exception, match="already working"):
            shop.loop()
    assert last_beat(shop) == before


def test_the_beacon_writes_the_host_without_its_domain(tmp_path: Path) -> None:
    beacon = Beacon(tmp_path, lambda: START, lambda line: None, 7, "Sean-MBP.local")
    beacon.between(1, "x")
    assert json.loads((tmp_path / "loop" / "heartbeat.json").read_text())["host"] == "sean-mbp"


def test_a_pid_the_file_cannot_hold_is_not_written_and_the_loop_is_told(tmp_path: Path) -> None:
    said: list[str] = []
    Beacon(tmp_path, lambda: START, said.append, 2**31).between(1, "x")
    assert said == ["loop: the heartbeat was not written (ValidationError)"]


def test_each_language_a_run_installs_adds_its_own_time_to_the_carry_limit() -> None:
    manifest, acceptance = slice_manifest(), slice_acceptance()
    shell = manifest.tasks[0]
    names = ["shell@project", "node@26", "go@1.27", "rust@1.100"]
    tasks = tuple(
        shell.model_copy(update={"id": f"t{i}", "environment": name})
        for i, name in enumerate(names)
    )
    checks = tuple(
        item.model_copy(update={"environment": names[i % 4]})
        for i, item in enumerate(acceptance.checks)
    )
    many = manifest.model_copy(update={"tasks": tasks})
    seen = acceptance.model_copy(update={"checks": checks})
    assert install_seconds(many, seen) == 4 * INSTALL
    one = many.model_copy(update={"tasks": tasks[:1]})
    plain = acceptance.model_copy(
        update={"checks": tuple(c.model_copy(update={"environment": names[0]}) for c in checks)}
    )
    assert install_seconds(one, plain) == INSTALL


def test_a_run_with_proofs_is_given_the_time_its_module_cache_may_take() -> None:
    plain = slice_acceptance()
    proving = plain.model_copy(update={"checks": (*plain.checks, lean("lean_build", 600))})
    assert lean_cache_seconds(proving) == WARM_SECONDS + AUDIT_SECONDS
    assert lean_cache_seconds(plain) == 0
