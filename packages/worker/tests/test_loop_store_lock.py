"""relay-worker loop and run against the store-wide loop lock, on both stores."""

import contextlib
import dataclasses
import fcntl
import json
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from loop_harness import Machine, states
from loop_harness import machine as machine
from loop_harness import submit as submit
from loop_harness import two_runs as two_runs

from relay_controller.checks import LOCAL
from relay_controller.environments import Sandboxes
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store import loop_lock_hold
from relay_store.backend import Backend, file_backend
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_loop_lock import DynamoLoopLock
from relay_store.errors import LoopLockHeldError, StoreUnavailableError
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore
from relay_store.loop_lock import Held, Holder, LoopLock, new_holder
from relay_store.loop_lock_hold import EXPIRED, TAKEN_OVER, TTL
from relay_store.scratch import Scratch
from relay_worker import loop_main
from relay_worker.loop_main import STORE_HELD
from relay_worker.run import RefusedError, work_run

FIXED = "another loop is already working this store: "


WARNING = "loop: renewing the store lock failed (StoreUnavailableError); it is tried again"


def elsewhere(holder: Holder) -> Holder:
    return holder.model_copy(update={"host": "other-machine"})


class Spy:
    """The store's lock, counting renewals and failing them while `away`."""

    def __init__(self, lock: LoopLock) -> None:
        self.lock = lock
        self.away = False
        self.renewed = threading.Event()
        self.at: datetime | None = None

    def take(self, holder: Holder, at: datetime, ttl: timedelta, exclusive: bool = False) -> Held:
        return self.lock.take(holder, at, ttl, exclusive)

    def renew(self, held: Held, at: datetime, ttl: timedelta) -> Held:
        if self.away:
            raise StoreUnavailableError("the table could not be read")
        renewed = self.lock.renew(held, at, ttl)
        self.at = at
        self.renewed.set()
        return renewed

    def renewed_since(self, at: datetime) -> bool:
        """Whether a renewal dated `at` or later happens within ten seconds."""
        deadline = time.monotonic() + 10
        while self.at is None or self.at < at:
            if time.monotonic() >= deadline or not self.renewed.wait(10):
                return False
            self.renewed.clear()
        return True

    def release(self, held: Held) -> None:
        self.lock.release(held)


@dataclasses.dataclass
class Setup:
    machine: Machine
    backend: Backend
    other: Backend
    kind: str

    def run(self, backend: Backend | None = None, **options: Any) -> int:
        m = self.machine
        settings: dict[str, Any] = {
            "month_limit_usd": Decimal("50.00"),
            "api_base": m.api_base,
            "once": True,
            "clock": m.clock,
            "sleep": m.clock.sleep,
            "sandboxes": Sandboxes(m.sandbox),
            "runner": LOCAL,
            "warn": m.said.append,
            "max_concurrent": 1,
            **options,
        }
        return loop_main.work_loop(backend or self.backend, **settings)

    def refused(self, backend: Backend | None = None) -> str:
        """Run a loop that must be refused the store lock, and return the sentence it said."""
        before = len(self.machine.said)
        assert self.run(backend or self.backend) == STORE_HELD
        said = self.machine.said[before:][-1]
        assert said.startswith(FIXED)
        return said

    def rival(self) -> Holder:
        """A loop of another machine."""
        return elsewhere(new_holder(self.machine.clock()))

    def rival_now(self) -> Held:
        """A loop on another machine takes the lock at the real time, as a one-shot run reads it."""
        now = datetime.now(UTC)
        return self.other.loop_lock.take(elsewhere(new_holder(now)), now, TTL)

    def notices(self) -> list[str]:
        path = self.machine.store.root / "loop" / "notices.jsonl"
        if not path.exists():
            return []
        return [json.loads(line)["reason"] for line in path.read_text().splitlines()]


@pytest.fixture(params=["file", "dynamodb"])
def setup(request: pytest.FixtureRequest, machine: Machine, tmp_path: Path) -> Setup:
    """One store, two scratch directories: this machine's, and another machine's."""
    backend = file_backend(machine.store.root)
    other_scratch = Scratch(tmp_path / "other-machine")
    if request.param == "dynamodb":
        dynamodb = request.getfixturevalue("dynamodb")
        table = request.getfixturevalue("table")
        lock = DynamoLoopLock(DynamoRecords(table, dynamodb))
        backend = dataclasses.replace(backend, loop_lock=lock)
    return Setup(
        machine, backend, dataclasses.replace(backend, scratch=other_scratch), request.param
    )


def test_a_second_loop_on_another_scratch_is_refused_with_the_fixed_sentence_and_starts_nothing(
    setup: Setup, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    version = setup.machine.store.run(run_id).version
    holder = setup.rival()
    setup.backend.loop_lock.take(holder, setup.machine.clock(), TTL)
    started = loop_lock_hold.when(holder.started_at)
    assert setup.refused(setup.other) == f"{FIXED}{holder.host}, started {started}"
    assert "sweep" not in setup.machine.order
    assert setup.machine.gateways == []
    assert setup.machine.sandbox.calls == []
    assert setup.machine.store.run(run_id).version == version
    assert not (setup.other.scratch.root / "runs").exists()


def test_a_loop_refused_the_lock_still_leaves_the_holder_in_place(
    setup: Setup, submit: Callable[..., str]
) -> None:
    submit("one")
    holder = setup.rival()
    held = setup.backend.loop_lock.take(holder, setup.machine.clock(), TTL)
    setup.refused()
    assert setup.backend.loop_lock.renew(held, setup.machine.clock(), TTL).holder == holder


def test_the_loop_holds_the_lock_while_it_works_and_gives_it_up_when_it_stops(
    setup: Setup, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    seen: list[str] = []

    def during(call: dict[str, Any]) -> None:
        with pytest.raises(LoopLockHeldError):
            setup.other.loop_lock.take(setup.rival(), setup.machine.clock(), TTL)
        if setup.kind == "dynamodb":
            seen.append(setup.refused(setup.other))

    setup.machine.before_post = during
    assert setup.run() == 0
    assert len(seen) == (setup.kind == "dynamodb")
    assert states(setup.machine, run_id) == [RunState.PUBLISHING]
    taken = setup.other.loop_lock.take(setup.rival(), setup.machine.clock(), TTL)
    assert taken.version == 0


def test_a_clean_stop_releases_and_the_next_start_takes_at_once(
    setup: Setup, submit: Callable[..., str]
) -> None:
    submit("one")
    assert setup.run() == 0
    assert setup.run(setup.other) == 0
    assert setup.run() == 0


def test_a_killed_loops_lock_blocks_the_next_start_until_its_ttl_has_passed(
    setup: Setup, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    dead = setup.rival()
    setup.backend.loop_lock.take(dead, setup.machine.clock(), TTL)
    setup.machine.clock.jump(TTL - timedelta(seconds=1))
    setup.refused(setup.other)
    setup.machine.clock.jump(timedelta(seconds=1))
    assert setup.run(setup.other) == 0
    assert states(setup.machine, run_id) == [RunState.PUBLISHING]


def test_a_killed_loops_lock_of_this_host_is_taken_at_once_on_the_file_store_only(
    setup: Setup, submit: Callable[..., str]
) -> None:
    run_id = submit("one")
    setup.backend.loop_lock.take(new_holder(setup.machine.clock()), setup.machine.clock(), TTL)
    if setup.kind == "file":
        assert setup.run() == 0
        assert states(setup.machine, run_id) == [RunState.PUBLISHING]
    else:
        setup.refused()
        setup.machine.clock.jump(TTL)
        assert setup.run() == 0


def test_a_lock_of_this_host_is_waited_for_while_a_controller_loop_is_alive_on_the_scratch(
    setup: Setup, submit: Callable[..., str]
) -> None:
    submit("one")
    setup.backend.loop_lock.take(new_holder(setup.machine.clock()), setup.machine.clock(), TTL)
    with setup.backend.scratch.loop_lock().open("ab") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        setup.refused()
    if setup.kind == "file":
        assert setup.run() == 0


def test_a_lock_of_an_earlier_boot_is_taken_at_once_and_one_of_this_boot_is_waited_for(
    setup: Setup, submit: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    submit("one")
    monkeypatch.setenv("RELAY_HOST_ID", "i-0abc")
    monkeypatch.setenv("RELAY_BOOT_ID", "boot-1")
    now = setup.machine.clock()
    setup.backend.loop_lock.take(elsewhere(new_holder(now)), now, TTL)
    setup.refused(setup.other)
    monkeypatch.setenv("RELAY_BOOT_ID", "boot-2")
    assert setup.run(setup.other) == 0


def test_a_step_longer_than_the_ttl_keeps_the_lock_because_the_timer_renews_it(
    setup: Setup, two_runs: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop_lock_hold, "RENEW_SECONDS", 0.01)
    spy = Spy(setup.backend.loop_lock)
    backend = dataclasses.replace(setup.backend, loop_lock=spy)
    stolen: list[str] = []

    def long_step(call: dict[str, Any]) -> None:
        if stolen:
            return
        setup.machine.clock.jump(TTL * 3)
        assert spy.renewed_since(setup.machine.clock())
        with pytest.raises(LoopLockHeldError):
            setup.other.loop_lock.take(setup.rival(), setup.machine.clock(), TTL)
        stolen.append("kept")

    setup.machine.before_post = long_step
    assert setup.run(backend) == 0
    assert stolen == ["kept"]
    assert len(setup.machine.worked()) == 2
    assert states(setup.machine, *two_runs) == [RunState.PUBLISHING, RunState.PUBLISHING]
    assert not [line for line in setup.machine.said if "store lock" in line]


def assert_one_step_only(setup: Setup, runs: tuple[str, str]) -> None:
    (worked,) = setup.machine.worked()
    (waiting,) = set(runs) - {worked}
    assert states(setup.machine, worked, waiting) == [RunState.PUBLISHING, RunState.QUEUED]


def test_a_loop_whose_lock_was_taken_over_finishes_its_step_and_starts_no_other(
    setup: Setup, two_runs: tuple[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    def taken_over(call: dict[str, Any]) -> None:
        setup.machine.clock.jump(TTL + timedelta(seconds=1))
        setup.other.loop_lock.take(setup.rival(), setup.machine.clock(), TTL)

    setup.machine.before_post = taken_over
    assert setup.run() == TAKEN_OVER
    assert_one_step_only(setup, two_runs)
    ours = [line for line in setup.machine.said if "store lock" in line]
    assert len(ours) == 1
    assert ours[0].endswith("was taken over by another loop, so no new step starts")
    assert setup.notices() == [ours[0].removeprefix("loop: ")]


def test_a_loop_that_cannot_reach_the_store_for_longer_than_the_ttl_stops_after_its_step(
    setup: Setup, two_runs: tuple[str, str]
) -> None:
    spy = Spy(setup.backend.loop_lock)
    backend = dataclasses.replace(setup.backend, loop_lock=spy)

    def away(call: dict[str, Any]) -> None:
        spy.away = True
        setup.machine.clock.jump(TTL + timedelta(seconds=1))

    setup.machine.before_post = away
    assert setup.run(backend) == EXPIRED
    assert_one_step_only(setup, two_runs)
    ours = [line for line in setup.machine.said if "store lock held by" in line]
    assert len(ours) == 1
    assert "was not renewed before it expired at" in ours[0]
    assert len(setup.notices()) == 1
    assert [line for line in setup.machine.said if "renewing the store lock" in line] == [WARNING]


def test_a_store_that_is_away_for_less_than_the_ttl_does_not_stop_the_loop(
    setup: Setup, two_runs: tuple[str, str]
) -> None:
    spy = Spy(setup.backend.loop_lock)
    backend = dataclasses.replace(setup.backend, loop_lock=spy)

    calls: list[int] = []

    def blip(call: dict[str, Any]) -> None:
        spy.away = not calls
        if not calls:
            setup.machine.clock.jump(timedelta(seconds=90))
        calls.append(1)

    setup.machine.before_post = blip
    assert setup.run(backend) == 0
    assert len(setup.machine.worked()) == 2
    assert [line for line in setup.machine.said if "store lock" in line] == [WARNING]


@pytest.fixture
def one_shot(setup: Setup, monkeypatch: pytest.MonkeyPatch, submit: Callable[..., str]) -> str:
    monkeypatch.setattr("relay_worker.run.available", lambda: True)
    monkeypatch.setattr("relay_worker.run.bind_address", lambda: "127.0.0.1")
    monkeypatch.setattr("relay_worker.run.build_image", lambda *a: "relay-python:test")

    @contextlib.contextmanager
    def serving(**options: Any) -> Iterator[Any]:
        yield type("Gateway", (), {"seed": lambda self, scope, nanos: None})()

    monkeypatch.setattr("relay_worker.run.serving", serving)
    return submit("one")


def _work_run(setup: Setup, run_id: str, backend: Backend) -> RunRecord:
    store = setup.machine.store
    return work_run(
        store,
        store,
        backend.scratch,
        run_id,
        evidence=FileEvidence(store.scratch),
        month_limit_usd=Decimal("50.00"),
        loop_lock=backend.loop_lock,
    )


def test_a_one_shot_run_holds_the_lock_while_it_works_and_is_refused_while_a_loop_does(
    setup: Setup, one_shot: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    during: list[str] = []

    def carried(*args: Any, **kwargs: Any) -> RunRecord:
        with pytest.raises(LoopLockHeldError):
            setup.rival_now()
        during.append("held")
        return setup.machine.store.run(one_shot)

    monkeypatch.setattr("relay_worker.run.carry", carried)
    _work_run(setup, one_shot, setup.backend)
    assert during == ["held"]
    setup.rival_now()
    with pytest.raises(RefusedError, match=FIXED):
        _work_run(setup, one_shot, setup.backend)


def test_a_one_shot_run_gives_the_lock_up_when_the_controller_fails(
    setup: Setup, one_shot: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> RunRecord:
        raise RuntimeError("the controller failed")

    monkeypatch.setattr("relay_worker.run.carry", broken)
    with pytest.raises(RuntimeError, match="controller failed"):
        _work_run(setup, one_shot, setup.backend)
    assert setup.rival_now().version == 0


def test_the_file_store_lock_sits_at_the_store_root_not_the_scratch(
    machine: Machine, tmp_path: Path
) -> None:
    store: LocalStore = machine.store
    other = dataclasses.replace(file_backend(store.root), scratch=Scratch(tmp_path / "elsewhere"))
    holder = elsewhere(new_holder(machine.clock()))
    other.loop_lock.take(holder, machine.clock(), TTL)
    assert (store.root / "loop-lock.json").exists()
    assert machine.run() == STORE_HELD
    assert holder.host in machine.said[-1]
