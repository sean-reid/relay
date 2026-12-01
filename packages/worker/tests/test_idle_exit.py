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
from relay_domain.lifecycle import RELEASE_PATTERN, HostUpdate
from relay_store.errors import StoreUnavailableError
from relay_store.local import LocalStore
from relay_store.local_lifecycle import LocalLifecycle
from relay_store.local_loop_lock import LocalLoopLock
from relay_worker.evidence_sync import upload_missing
from relay_worker.idle_exit import HOST_UPDATE_VARIABLE, release_of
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
    assert order[:5] == ["evidence", "publisher", "gateway", "heartbeat", "sleep"]
    assert order[-1] == "release"
    assert order.count("sleep") == 1
    assert (machine.clock.now - NOVEMBER).total_seconds() >= AFTER


def test_the_heartbeat_carries_the_idle_mark_and_the_record_what_the_loop_knew(
    machine: Machine,
    waiting: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiting("one")
    monkeypatch.setenv("RELAY_HOST_ID", "i-0abc")
    monkeypatch.setenv("RELAY_BOOT_ID", "boot-7")
    monkeypatch.setenv(HOST_UPDATE_VARIABLE, "code_failed")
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
    record = LocalLifecycle(machine.store).read()
    assert record is not None
    assert record.sleep is None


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
    assert idle(machine) == 1
    assert machine.clock.slept == [2.0, 2.0]
    assert "run_loop" not in machine.order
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
