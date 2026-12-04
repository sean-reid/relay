"""The idle exit's writes to the lifecycle record, on the file store and on DynamoDB."""

import dataclasses
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cloud_fixtures import dynamo as dynamo
from relay_controller.heartbeat import Beacon, Heartbeat
from relay_controller.idling import IDLE, IdleExit, Sleeping
from relay_controller.lifebeat import EVERY, LifeBeats
from relay_domain.lifecycle import HostUpdate, Parked, Stopped, Why, still_parked
from relay_store.backend import Backend, file_backend
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.errors import DamagedLifecycleError, StoreUnavailableError
from relay_store.local_lifecycle import FILE, LocalLifecycle
from relay_worker import lifecycle_main
from relay_worker.idle_exit import LockLostError, idle_exit, woke

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
RUN = "0194f5a0-0000-7000-8000-000000000001"
LIMIT = Decimal("40.00")
ENVIRONMENT = {"RELAY_RELEASE": "v1.4.0"}
DAY = timedelta(days=1)


@pytest.fixture(params=["file", "dynamodb"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    """A backend whose lifecycle record is on each store; the rest is the file store."""
    base = file_backend(tmp_path / "store")
    if request.param == "file":
        return base
    dynamo: DynamoRecords = request.getfixturevalue("dynamo")
    return dataclasses.replace(base, lifecycle=DynamoLifecycle(dynamo))


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def write_heartbeat(
    root: Path, now: datetime, stopped: bool = False, idle: bool = False
) -> Heartbeat:
    """Write the heartbeat a live loop of this process would, and return it."""
    written: list[Heartbeat] = []
    beacon = Beacon(
        root,
        lambda: now,
        print,
        os.getpid(),
        host="mac",
        started_at=at(-3600),
        boot="boot-1",
        observer=written.append,
    )
    beacon.between(3, "carry run-1")
    if stopped:
        beacon.stopped(3, "carry run-1", idle=idle)
    return written[-1]


def sleeping(parked: tuple[Parked, ...] = (), wake_at: datetime | None = None) -> Sleeping:
    return Sleeping(wake_at, at(-86400), parked)


def exit_for(
    backend: Backend, lock_lost: bool = False, stopped: Callable[[], None] | None = None
) -> IdleExit:
    return idle_exit(
        backend,
        after=60.0,
        min_uptime=0.0,
        started=0.0,
        month_limit_usd=LIMIT,
        flush=lambda: None,
        lock_lost=lambda now: lock_lost,
        environ=ENVIRONMENT,
        host_update=HostUpdate.OS_FAILED,
        stopped=stopped,
    )


def test_the_sleep_record_holds_what_the_loop_knew_and_the_starter_reads_it_as_parked(
    backend: Backend,
) -> None:
    parked = (Parked(run_id=RUN, version=4, why=Why.HOLD),)
    exit_for(backend).record(sleeping(parked, at(7200)), at(100))
    record = backend.lifecycle.read()
    assert record is not None
    assert record.sleep is not None
    sleep = record.sleep
    assert (sleep.slept_at, sleep.wake_at, sleep.cutover_at) == (at(100), at(7200), at(-86400))
    assert (sleep.release, sleep.limit_usd, sleep.status) == ("v1.4.0", LIMIT, IDLE)
    assert sleep.host_update.value == "os_failed"
    assert sleep.parked == parked

    def parked_at(now: datetime, version: int = 4, act: datetime | None = None) -> bool:
        return still_parked(
            parked[0], sleep, run_version=version, newest_owner_act=act, now=now, cap=DAY
        )

    assert parked_at(at(101))
    assert parked_at(at(7199))
    assert not parked_at(at(7200))
    assert not parked_at(at(101), version=5)
    assert not parked_at(at(101), act=at(100))
    assert parked_at(at(101), act=at(99))
    owner_only = sleep.model_copy(update={"wake_at": None})
    parked_until_the_cap = still_parked(
        parked[0], owner_only, run_version=4, newest_owner_act=None, now=at(100) + DAY, cap=DAY
    )
    assert not parked_until_the_cap
    assert still_parked(
        parked[0],
        owner_only,
        run_version=4,
        newest_owner_act=None,
        now=at(100) + DAY - timedelta(seconds=1),
        cap=DAY,
    )


def test_the_dropped_notice_count_and_a_damaged_park_survive_the_store(backend: Backend) -> None:
    parked = (
        Parked(run_id=RUN, version=None, why=Why.DAMAGED),
        Parked(run_id="0194f5a0-0000-7000-8000-000000000002", version=6, why=Why.DAMAGED),
    )
    leaving = dataclasses.replace(sleeping(parked), dropped_notices=3)
    exit_for(backend).record(leaving, at(100))
    record = backend.lifecycle.read()
    assert record is not None
    assert record.sleep is not None
    assert record.sleep.dropped_notices == 3
    assert record.sleep.parked == parked


def test_a_sleep_with_nothing_dropped_is_stored_without_the_count_older_readers_refuse(
    backend: Backend,
) -> None:
    exit_for(backend).record(sleeping(), at(100))
    record = backend.lifecycle.read()
    assert record is not None
    assert record.sleep is not None
    assert record.sleep.dropped_notices == 0
    assert '"dropped_notices"' not in record.model_dump_json()
    if isinstance(backend.lifecycle, LocalLifecycle):
        assert "dropped_notices" not in (backend.scratch.root / FILE).read_text()


def test_a_sleep_is_not_written_once_the_store_lock_is_lost(backend: Backend) -> None:
    with pytest.raises(LockLostError):
        exit_for(backend, lock_lost=True).record(sleeping(), at(100))
    assert backend.lifecycle.read() is None


def test_waking_clears_the_sleep_and_the_old_beat(backend: Backend) -> None:
    lifecycle = backend.lifecycle
    LifeBeats(lifecycle, lambda: at(50), print)(write_heartbeat(backend.scratch.root, at(50)))
    exit_for(backend).record(sleeping(), at(100))
    stored = lifecycle.read()
    assert stored is not None
    assert stored.sleep is not None
    assert stored.beat is not None
    woke(lifecycle, lambda: at(500), print, lambda seconds: None)
    cleared = lifecycle.read()
    assert cleared is not None
    assert (cleared.sleep, cleared.beat) == (None, None)
    assert cleared.version == stored.version + 1


def test_the_loops_beats_carry_the_process_and_sleeping_beats_come_once_a_minute(
    backend: Backend,
) -> None:
    now = [at(0)]
    beats = LifeBeats(backend.lifecycle, lambda: now[0], print)
    stepping = Heartbeat(
        at=at(0),
        pid=1,
        host="mac",
        cycle=3,
        last="carry run-1",
        limit_seconds=600,
        step="carry",
        run=RUN,
        step_started_at=at(0),
        started_at=at(-3600),
        boot="boot-1",
    )
    beats(stepping)
    first = backend.lifecycle.read()
    assert first is not None
    assert first.beat is not None
    beat = first.beat
    assert (beat.host, beat.step, beat.cycle, beat.boot) == ("mac", "carry", 3, "boot-1")
    assert (beat.started_at, beat.at) == (at(-3600), at(0))
    asleep = stepping.model_copy(update={"step": None, "sleeping_until": at(15)})
    for second in (15, 30, 45):
        now[0] = at(second)
        beats(asleep)
    assert backend.lifecycle.read() == first
    now[0] = at(0) + EVERY
    beats(asleep)
    later = backend.lifecycle.read()
    assert later is not None
    assert later.beat is not None
    assert (later.beat.at, later.beat.step) == (at(60), None)
    in_hook = stepping.model_copy(update={"step": "hold"})
    now[0] = at(61) + EVERY
    beats(in_hook)
    held = backend.lifecycle.read()
    assert held is not None
    assert held.beat is not None
    assert held.beat.step == "hold"
    now[0] = at(62) + EVERY
    beats(in_hook)
    assert backend.lifecycle.read() == held
    now[0] = at(200) + EVERY
    beats(asleep.model_copy(update={"stopped": True, "idle": True}))
    assert backend.lifecycle.read() == held


def test_a_beat_the_store_refuses_is_said_once_per_kind_and_never_raises(
    backend: Backend,
) -> None:
    said: list[str] = []
    heartbeat = write_heartbeat(backend.scratch.root, at(0))
    LifeBeats(backend.lifecycle, lambda: at(3600), said.append)(heartbeat)
    behind = LifeBeats(backend.lifecycle, lambda: at(0), said.append)
    for _ in range(3):
        behind(heartbeat)
    assert len(said) == 1
    assert "LifecycleTimeError" in said[0]


def test_a_start_that_cannot_clear_a_damaged_record_tries_three_times_and_says_so(
    tmp_path: Path,
) -> None:
    backend = file_backend(tmp_path / "store")
    backend.scratch.root.mkdir(parents=True)
    (backend.scratch.root / FILE).write_text("{not json")
    said: list[str] = []
    pauses: list[float] = []
    assert not woke(backend.lifecycle, lambda: at(1), said.append, pauses.append)
    line = "loop: the lifecycle record was not cleared at the start (DamagedLifecycleError)"
    assert said == [line] * 3
    assert pauses == [2.0, 2.0]
    with pytest.raises(DamagedLifecycleError):
        backend.lifecycle.read()


def test_a_start_that_fails_twice_and_then_clears_the_record_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = file_backend(tmp_path / "store")
    exit_for(backend).record(sleeping(), at(10))
    real = LocalLifecycle.woke
    failures = [StoreUnavailableError("away"), StoreUnavailableError("away")]

    def flaky(self: LocalLifecycle, when: datetime) -> Any:
        if failures:
            raise failures.pop()
        return real(self, when)

    monkeypatch.setattr(LocalLifecycle, "woke", flaky)
    assert woke(backend.lifecycle, lambda: at(20), lambda line: None, lambda seconds: None)
    stored = backend.lifecycle.read()
    assert stored is not None
    assert stored.sleep is None


def test_the_one_shot_beat_writes_the_loops_beat_dated_now_when_the_loop_is_alive(
    backend: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_heartbeat(backend.scratch.root, at(0))
    monkeypatch.setattr(lifecycle_main, "open_backend", lambda store: backend)
    monkeypatch.setattr(lifecycle_main, "this_host", lambda: "mac")
    said: list[str] = []
    assert lifecycle_main.lifecycle_beat(None, lambda: at(90), said.append) == 0
    record = backend.lifecycle.read()
    assert record is not None
    assert record.beat is not None
    beat = record.beat
    assert (beat.at, beat.host, beat.cycle, beat.boot) == (at(90), "mac", 3, "boot-1")
    assert beat.started_at == at(-3600)
    assert said == []


def test_the_one_shot_beat_writes_nothing_for_a_loop_that_stopped_idle(
    backend: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_heartbeat(backend.scratch.root, at(0), stopped=True, idle=True)
    monkeypatch.setattr(lifecycle_main, "open_backend", lambda store: backend)
    said: list[str] = []
    assert lifecycle_main.lifecycle_beat(None, lambda: at(90), said.append) == 0
    assert backend.lifecycle.read() is None
    assert said == ["no live loop: loop stopped idle"]


def test_the_one_shot_beat_fails_when_the_store_refuses_a_beat_dated_before_the_last_write(
    backend: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_heartbeat(backend.scratch.root, at(0))
    monkeypatch.setattr(lifecycle_main, "open_backend", lambda store: backend)
    monkeypatch.setattr(lifecycle_main, "this_host", lambda: "mac")
    said: list[str] = []
    assert lifecycle_main.lifecycle_beat(None, lambda: at(100), said.append) == 0
    assert lifecycle_main.lifecycle_beat(None, lambda: at(10), said.append) == 1
    assert said == ["the store refused the beat (LifecycleTimeError)"]


def test_the_stopped_beat_follows_the_sleep_and_says_the_loop_stopped_idle(
    backend: Backend,
) -> None:
    beats = LifeBeats(backend.lifecycle, lambda: at(101), print)
    beats(write_heartbeat(backend.scratch.root, at(50)))
    heartbeat = write_heartbeat(backend.scratch.root, at(99), stopped=True, idle=True)
    beats(heartbeat)
    exit_for(backend, stopped=beats.stopped).record(sleeping(), at(100))
    record = backend.lifecycle.read()
    assert record is not None
    assert record.sleep is not None
    assert record.beat is not None
    assert (record.beat.stopped, record.beat.at) == (Stopped.IDLE, at(101))
    assert (record.beat.cycle, record.beat.boot) == (3, "boot-1")
    assert record.version == 2


def test_a_stopped_loop_that_was_not_idle_leaves_no_stopped_beat(backend: Backend) -> None:
    beats = LifeBeats(backend.lifecycle, lambda: at(101), print)
    beats(write_heartbeat(backend.scratch.root, at(99), stopped=True, idle=False))
    beats.stopped()
    assert backend.lifecycle.read() is None


def test_no_stopped_beat_is_written_once_the_store_lock_is_lost(backend: Backend) -> None:
    told: list[str] = []
    with pytest.raises(LockLostError):
        exit_for(backend, lock_lost=True, stopped=lambda: told.append("stopped")).record(
            sleeping(), at(100)
        )
    assert told == []


def test_the_beat_names_the_host_id_and_falls_back_to_the_host_name(
    backend: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    heartbeat = write_heartbeat(backend.scratch.root, at(0))
    hosts: list[str] = []
    for named in ("i-0abc", "", "has space"):
        monkeypatch.setenv("RELAY_HOST_ID", named)
        LifeBeats(backend.lifecycle, lambda: at(10 + len(hosts)), print)(heartbeat)
        stored = backend.lifecycle.read()
        assert stored is not None
        assert stored.beat is not None
        hosts.append(stored.beat.host)
    assert hosts == ["i-0abc", "mac", "mac"]


def test_a_start_up_phase_is_beaten_for_until_its_limit_and_no_longer(
    backend: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[Heartbeat] = []
    Beacon(
        backend.scratch.root,
        lambda: at(0),
        print,
        os.getpid(),
        host="mac",
        started_at=at(0),
        observer=written.append,
    ).starting("sweeping leftover containers")
    assert written[0].step == "start"
    monkeypatch.setattr(lifecycle_main, "open_backend", lambda store: backend)
    monkeypatch.setattr(lifecycle_main, "this_host", lambda: "mac")
    said: list[str] = []
    assert lifecycle_main.lifecycle_beat(None, lambda: at(29 * 60), said.append) == 0
    record = backend.lifecycle.read()
    assert record is not None
    assert record.beat is not None
    assert (record.beat.at, record.beat.step, record.beat.cycle) == (at(29 * 60), "start", 0)
    assert lifecycle_main.lifecycle_beat(None, lambda: at(31 * 60), said.append) == 0
    assert backend.lifecycle.read() == record
    assert said == ["no live loop: loop stopped: silent past its own limit"]
