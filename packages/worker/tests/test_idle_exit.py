"""relay-worker loop --exit-when-idle: the order it stops in, the record it leaves, and the beats."""

import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from loop_harness import NOVEMBER, Machine
from loop_harness import machine as machine
from slice_support import GOOD, init_repo, submit_local_slice

import relay_worker.idle_exit as idle_module
from relay_controller.autopublish import AutoPublisher
from relay_controller.heartbeat import Beacon
from relay_domain.lifecycle import RELEASE_PATTERN, HostUpdate, Stopped
from relay_store.errors import StoreUnavailableError
from relay_store.local import LocalStore
from relay_store.local_lifecycle import LocalLifecycle
from relay_store.local_loop_lock import LocalLoopLock
from relay_worker import loop_main
from relay_worker.evidence_sync import upload_missing
from relay_worker.host_update import RUN_DIRECTORY_VARIABLE
from relay_worker.idle_exit import release_of
from relay_worker.loop_main import WAKE_FAILED
from relay_worker.standby import Standby

AFTER = 120.0
LIMIT = Decimal("50.00")


@pytest.fixture
def waiting(tmp_path: Path, store: LocalStore) -> Callable[[str], str]:
    """Submit the first task alone with a policy that publishes on request, so the run ends
    waiting in publishing and the loop has nothing left to do."""
    repo = init_repo(tmp_path / "project")

    def named(name: str) -> str:
        def first_task(run: dict[str, Any]) -> None:
            run["project_id"] = f"idle-{name}"
            run["tasks"] = run["tasks"][:1]
            run["policy"]["publication"] = "on_request"

        def its_check(checks: dict[str, Any]) -> None:
            checks["checks"] = checks["checks"][:1]

        return submit_local_slice(repo, store, first_task, its_check, NOVEMBER)

    return named


def idle(machine: Machine, **options: Any) -> int:
    return machine.run(
        script=GOOD,
        api_base=None,
        once=False,
        exit_when_idle=AFTER,
        monotonic=lambda: (machine.clock.now - NOVEMBER).total_seconds(),
        **options,
    )


def watch_order(machine: Machine, patch: pytest.MonkeyPatch) -> list[str]:
    """Record, in order, the calls the idle exit makes on the real objects; each still runs."""
    order: list[str] = []

    def spy(owner: Any, name: str, label: str) -> None:
        real = getattr(owner, name)

        def call(*args: Any, **named: Any) -> Any:
            order.append(label)
            return real(*args, **named)

        patch.setattr(owner, name, call)

    spy(idle_module, "upload_missing", "evidence")
    spy(AutoPublisher, "close", "publisher")
    spy(Standby, "close", "gateway")
    spy(Beacon, "stopped", "heartbeat")
    spy(LocalLifecycle, "sleep", "sleep")
    real_beat = LocalLifecycle.beat

    def beat(self: LocalLifecycle, found: Any) -> Any:
        if found.stopped is not None:
            order.append("stopped beat")
        return real_beat(self, found)

    patch.setattr(LocalLifecycle, "beat", beat)
    spy(LocalLoopLock, "release", "release")
    return order


def test_the_loop_exits_10_with_the_work_done_and_flushes_in_order(
    machine: Machine,
    waiting: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = waiting("one")
    order = watch_order(machine, monkeypatch)
    assert idle(machine) == 10
    assert machine.store.run(run_id).state.value == "publishing"
    assert order[:6] == ["evidence", "publisher", "gateway", "heartbeat", "sleep", "stopped beat"]
    assert order[-1] == "release"
    assert order.count("sleep") == 1
    assert (machine.clock.now - NOVEMBER).total_seconds() >= AFTER


def host_files(where: Path, **results: str) -> Path:
    """A run directory holding the result files the update units leave."""
    directory = where / "run"
    directory.mkdir(exist_ok=True)
    for kind, result in results.items():
        (directory / f"update-{kind}.result").write_text(result + "\n")
    return directory


def test_the_heartbeat_carries_the_idle_mark_and_the_record_what_the_loop_knew(
    machine: Machine,
    waiting: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    waiting("one")
    monkeypatch.setenv("RELAY_HOST_ID", "i-0abc")
    monkeypatch.setenv("RELAY_BOOT_ID", "boot-7")
    monkeypatch.setenv(RUN_DIRECTORY_VARIABLE, str(host_files(tmp_path, os="ok", code="failed")))
    assert idle(machine, month_limit_usd=LIMIT) == 10
    beat = json.loads((machine.store.root / "loop" / "heartbeat.json").read_text())
    assert (beat["stopped"], beat["idle"]) == (True, True)
    record = LocalLifecycle(machine.store).read()
    assert record is not None
    assert record.sleep is not None
    sleep = record.sleep
    assert sleep.status == 10
    assert sleep.limit_usd == LIMIT
    assert sleep.host_update is HostUpdate.CODE_FAILED
    assert sleep.wake_at is None
    assert sleep.parked == ()
    assert sleep.slept_at == machine.clock.now
    assert sleep.slept_at - sleep.cutover_at > timedelta(0)
    assert re.fullmatch(RELEASE_PATTERN, sleep.release)
    assert release_of({}) == sleep.release
    assert record.beat is not None
    assert record.beat.boot == "boot-7"
    assert record.beat.host == "i-0abc"
    assert record.beat.stopped is Stopped.IDLE
    assert record.beat.started_at == NOVEMBER
    assert record.beat.cycle >= 1


def test_a_sleep_that_cannot_be_written_exits_with_a_failure_and_still_gives_the_lock_up_last(
    machine: Machine,
    waiting: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting("one")
    order = watch_order(machine, monkeypatch)

    def refused(self: LocalLifecycle, sleep: Any, at: datetime) -> Any:
        order.append("refused")
        raise StoreUnavailableError("the table is away")

    monkeypatch.setattr(LocalLifecycle, "sleep", refused)
    assert idle(machine) == 1
    assert order[:5] == ["evidence", "publisher", "gateway", "heartbeat", "refused"]
    assert order[-1] == "release"
    assert "stopped beat" not in order
    record = LocalLifecycle(machine.store).read()
    assert record is not None
    assert record.sleep is None
    assert record.beat is None or record.beat.stopped is None


def test_a_flush_step_that_fails_does_not_stop_the_later_ones(
    machine: Machine,
    waiting: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting("one")
    order = watch_order(machine, monkeypatch)

    def broken(*args: Any, **named: Any) -> Any:
        order.append("evidence")
        raise OSError("the disk went away")

    monkeypatch.setattr(idle_module, "upload_missing", broken)
    assert idle(machine) == 10
    assert order[:5] == ["evidence", "publisher", "gateway", "heartbeat", "sleep"]
    assert any(
        "uploading evidence before the idle exit failed (OSError)" in s for s in machine.said
    )


def test_a_restart_clears_the_sleep_and_the_old_beat_and_beats_again(
    machine: Machine, waiting: Callable[[str], str]
) -> None:
    waiting("one")
    assert idle(machine) == 10
    slept = LocalLifecycle(machine.store).read()
    assert slept is not None
    assert slept.sleep is not None
    assert slept.beat is not None
    machine.clock.jump(timedelta(hours=1))
    assert machine.run(script=GOOD, api_base=None, once=True) == 0
    woke = LocalLifecycle(machine.store).read()
    assert woke is not None
    assert woke.sleep is None
    assert woke.beat is not None
    assert woke.beat.started_at > slept.beat.started_at
    assert woke.beat.at > slept.beat.at


def test_a_loop_without_the_option_never_writes_a_sleep(
    machine: Machine, waiting: Callable[[str], str]
) -> None:
    waiting("one")
    assert machine.run(script=GOOD, api_base=None, once=True) == 0
    record = LocalLifecycle(machine.store).read()
    assert record is not None
    assert record.sleep is None


def test_the_release_is_the_environment_then_the_release_directory_then_the_version(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "0123456789abcdef0123456789abcdef01234567"
    (tree / ".venv").mkdir(parents=True)
    assert release_of({"RELAY_RELEASE": "v1.2.3"}, tree / ".venv") == "v1.2.3"
    assert release_of({}, tree / ".venv") == tree.name
    assert release_of({}, tmp_path / "work" / ".venv") == release_of({})


def test_a_start_that_cannot_clear_the_record_exits_before_any_cycle(
    machine: Machine, waiting: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = waiting("one")

    def refused(self: LocalLifecycle, at: datetime) -> Any:
        raise StoreUnavailableError("the table is away")

    monkeypatch.setattr(LocalLifecycle, "woke", refused)
    assert idle(machine) == WAKE_FAILED == 12
    assert machine.clock.slept == [2.0, 2.0]
    assert "run_loop" not in machine.order
    assert any("exits 12 to be started again" in line for line in machine.said)
    assert not (machine.store.root / "loop" / "heartbeat.json").exists()
    assert LocalLifecycle(machine.store).read() is None
    assert machine.store.run(run_id).state.value == "queued"


def test_a_start_that_clears_the_record_on_the_third_try_runs_the_loop(
    machine: Machine, waiting: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting("one")
    real = LocalLifecycle.woke
    failures = [StoreUnavailableError("away"), StoreUnavailableError("away")]

    def flaky(self: LocalLifecycle, at: datetime) -> Any:
        if failures:
            raise failures.pop()
        return real(self, at)

    monkeypatch.setattr(LocalLifecycle, "woke", flaky)
    assert idle(machine) == 10
    assert machine.clock.slept[:2] == [2.0, 2.0]


def test_a_run_submitted_during_the_flush_takes_the_sleep_back_and_exits_with_a_failure(
    machine: Machine, waiting: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting("one")
    real = upload_missing
    late: list[str] = []

    def submitting(*args: Any, **named: Any) -> Any:
        late.append(waiting("late"))
        return real(*args, **named)

    monkeypatch.setattr("relay_worker.idle_exit.upload_missing", submitting)
    assert idle(machine) == 1
    record = LocalLifecycle(machine.store).read()
    assert record is not None
    assert record.sleep is None
    assert machine.store.run(late[0]).state.value == "queued"


def test_the_release_comes_from_the_tree_the_current_link_points_at(tmp_path: Path) -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    tree = tmp_path / "releases" / sha
    (tree / ".venv").mkdir(parents=True)
    (tmp_path / "current").symlink_to(tree)
    assert release_of({}, tmp_path / "current" / ".venv") == sha


def test_the_first_beat_follows_the_wake_and_comes_before_any_start_up_work_and_each_phase_beats(
    machine: Machine, waiting: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting("one")
    life = LocalLifecycle(machine.store)
    seen: dict[str, tuple[Any, ...]] = {}

    def look(name: str) -> None:
        record = life.read()
        file = json.loads((machine.store.root / "loop" / "heartbeat.json").read_text())
        stored = None if record is None or record.beat is None else record.beat.step
        seen[name] = (stored, file["step"], file["last"], file["limit_seconds"], file["cycle"])

    def first_call(name: str) -> None:
        if name not in seen:
            look(name)

    def watching(owner: Any, name: str, label: str) -> None:
        real = getattr(owner, name)

        def call(*args: Any, **named: Any) -> Any:
            look(label)
            return real(*args, **named)

        monkeypatch.setattr(owner, name, call)

    real_available = loop_main.available  # type: ignore[attr-defined]

    def available() -> bool:
        first_call("gateway")
        return real_available()

    monkeypatch.setattr(loop_main, "available", available)
    real_woke = LocalLifecycle.woke

    def woke(self: LocalLifecycle, at: datetime) -> Any:
        heartbeat_file[0] = (machine.store.root / "loop" / "heartbeat.json").exists()
        return real_woke(self, at)

    heartbeat_file = [True]
    monkeypatch.setattr(LocalLifecycle, "woke", woke)
    for name in ("sweep", "recover_attempts", "upload_missing", "run_loop"):
        watching(loop_main, name, name)
    assert idle(machine) == 10
    assert heartbeat_file == [False]
    starting = {
        "sweep": ("sweeping leftover containers", 600),
        "recover_attempts": ("recovering killed attempts", 1800),
        "upload_missing": ("uploading and counting evidence", 1800),
        "gateway": ("starting the gateway", 600),
        "run_loop": ("first cycle", 600),
    }
    for label, (phase, limit) in starting.items():
        assert seen[label] == ("start", "start", f"starting: {phase}", limit, 0), label


def test_the_stopped_beat_the_store_refuses_is_told_and_the_exit_still_records_the_sleep(
    machine: Machine, waiting: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting("one")
    real = LocalLifecycle.beat

    def refusing(self: LocalLifecycle, found: Any) -> Any:
        if found.stopped is not None:
            raise StoreUnavailableError("the table is away")
        return real(self, found)

    monkeypatch.setattr(LocalLifecycle, "beat", refusing)
    assert idle(machine) == 10
    record = LocalLifecycle(machine.store).read()
    assert record is not None
    assert record.sleep is not None
    assert record.beat is not None
    assert record.beat.stopped is None
    assert [s for s in machine.said if "lifecycle beat was not written" in s] == [
        "loop: the lifecycle beat was not written (StoreUnavailableError); the loop goes on"
    ]


def test_the_gateway_is_down_and_the_heartbeat_marked_when_the_real_loop_writes_the_sleep(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "project")

    def first_task(run: dict[str, Any]) -> None:
        run["project_id"] = "idle-gateway"
        run["tasks"] = run["tasks"][:1]
        run["tasks"][0]["environment"] = "shell@project"
        run["policy"]["publication"] = "on_request"

    def its_check(checks: dict[str, Any]) -> None:
        checks["checks"] = checks["checks"][:1]

    run_id = submit_local_slice(repo, store, first_task, its_check, NOVEMBER)
    seen: list[tuple[bool, Any]] = []
    real = LocalLifecycle.sleep

    def looking(self: LocalLifecycle, sleep: Any, at: datetime) -> Any:
        mark = json.loads((machine.store.root / "loop" / "heartbeat.json").read_text())
        seen.append((machine.gateways[0].alive(), (mark.get("stopped"), mark.get("idle"))))
        return real(self, sleep, at)

    monkeypatch.setattr(LocalLifecycle, "sleep", looking)
    status = machine.run(
        once=False,
        exit_when_idle=AFTER,
        monotonic=lambda: (machine.clock.now - NOVEMBER).total_seconds(),
    )
    assert status == 10
    assert machine.store.run(run_id).state.value == "publishing"
    assert seen == [(False, (True, True))]
