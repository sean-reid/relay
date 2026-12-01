import contextlib
import threading
from datetime import datetime, timedelta

import pytest
from loop_lock_fixture import at, damage, holder

from relay_store import loop_lock_hold
from relay_store.errors import (
    DamagedLoopLockError,
    LoopLockHeldError,
    LoopLockTimeError,
    StoreUnavailableError,
)
from relay_store.loop_lock import Held, Holder, LoopLock
from relay_store.loop_lock_hold import EXPIRED, TAKEN_OVER, TTL, LoopLockHold, holding
from relay_store.records import Records


class Clock:
    def __init__(self) -> None:
        self.now = at(1000)

    def __call__(self) -> datetime:
        return self.now

    def jump(self, by: timedelta) -> None:
        self.now += by


class Watched:
    """The lock under test, counting renewals and failing them while `away`."""

    def __init__(self, lock: LoopLock) -> None:
        self.lock = lock
        self.renewals = 0
        self.attempts = 0
        self.away = False
        self.error: Exception | None = None
        self.tried = threading.Event()
        self.renewed = threading.Event()

    def take(self, holder: Holder, at: datetime, ttl: timedelta, exclusive: bool = False) -> Held:
        return self.lock.take(holder, at, ttl, exclusive)

    def renew(self, held: Held, at: datetime, ttl: timedelta) -> Held:
        self.attempts += 1
        self.tried.set()
        if self.error is not None:
            raise self.error
        if self.away:
            raise StoreUnavailableError("the table could not be read")
        renewed = self.lock.renew(held, at, ttl)
        self.renewals += 1
        self.renewed.set()
        return renewed

    def release(self, held: Held) -> None:
        self.lock.release(held)


class Hold:
    def __init__(self, lock: LoopLock, every: float | None = None) -> None:
        self.clock = Clock()
        self.stopped = threading.Event()
        self.said: list[str] = []
        self.speakers: list[threading.Thread] = []
        self.notices: list[tuple[str, datetime]] = []
        self.lock = Watched(lock)
        self.every = every

    def speak(self, line: str) -> None:
        self.said.append(line)
        self.speakers.append(threading.current_thread())

    def holding(self) -> "contextlib.AbstractContextManager[LoopLockHold]":
        return holding(
            self.lock,
            self.clock,
            self.stopped,
            self.speak,
            lambda sentence, when: self.notices.append((sentence, when)),
            RuntimeError,
            self.every,
        )


def test_a_second_loop_is_refused_with_one_sentence_naming_the_first(lock: LoopLock) -> None:
    first, second = Hold(lock), Hold(lock)
    with first.holding(), pytest.raises(RuntimeError) as refused, second.holding():
        raise AssertionError("the second loop started")
    assert str(refused.value).startswith("another loop is already working this store: ")
    assert str(refused.value).endswith(f"started {loop_lock_hold.when(first.clock.now)}")
    assert not second.lock.renewals


def test_the_lock_is_given_up_when_the_block_ends_and_taken_at_once_after(lock: LoopLock) -> None:
    hold = Hold(lock)
    with hold.holding():
        pass
    with Hold(lock).holding():
        pass


def test_the_lock_is_given_up_when_the_block_raises(lock: LoopLock) -> None:
    hold = Hold(lock)
    with pytest.raises(KeyError), hold.holding():
        raise KeyError("boom")
    with Hold(lock).holding():
        pass


def test_a_check_inside_the_beat_does_not_renew_and_one_past_it_does(lock: LoopLock) -> None:
    hold = Hold(lock, every=100)
    with hold.holding() as held:
        hold.clock.jump(timedelta(seconds=99))
        assert not held.check(hold.clock())
        assert hold.lock.renewals == 0
        hold.clock.jump(timedelta(seconds=2))
        assert not held.check(hold.clock())
        assert hold.lock.renewals == 1
    assert hold.said == []


def test_a_long_step_keeps_the_lock_because_a_timer_renews_it(lock: LoopLock) -> None:
    hold = Hold(lock, every=0.01)
    with hold.holding() as held:
        hold.clock.jump(TTL * 3)
        assert hold.lock.renewed.wait(10)
        assert not held.check(hold.clock())
        with pytest.raises(LoopLockHeldError):
            lock.take(holder("other"), hold.clock(), TTL)
    assert hold.said == []
    assert not hold.stopped.is_set()


def test_the_timer_stops_with_the_block_and_never_keeps_the_process_alive(lock: LoopLock) -> None:
    hold = Hold(lock, every=0.01)
    with hold.holding() as held:
        thread = held._thread
        assert thread.daemon
        assert thread.is_alive()
    assert not thread.is_alive()
    threads: list[threading.Thread] = []

    def fail() -> None:
        with hold.holding() as other:
            threads.append(other._thread)
            raise KeyError("boom")

    with pytest.raises(KeyError):
        fail()
    assert not threads[0].is_alive()


def test_a_lock_taken_over_after_an_expiry_stops_the_loop_once_with_one_line_and_one_notice(
    lock: LoopLock,
) -> None:
    hold = Hold(lock)
    with hold.holding() as held:
        hold.clock.jump(TTL + timedelta(seconds=1))
        taker = holder("other")
        lock.take(taker, hold.clock(), TTL)
        assert held.check(hold.clock())
        assert held.check(hold.clock())
        assert held.status == TAKEN_OVER
        assert hold.stopped.is_set()
    assert len(hold.said) == 1
    assert hold.said[0].startswith("loop: the store lock held by ")
    assert "was taken over by another loop, so no new step starts" in hold.said[0]
    assert [sentence for sentence, _ in hold.notices] == [hold.said[0].removeprefix("loop: ")]


def test_the_timer_finding_the_lock_taken_stops_the_loop_before_its_next_step(
    lock: LoopLock,
) -> None:
    hold = Hold(lock, every=0.01)
    with hold.holding() as held:
        hold.clock.jump(TTL + timedelta(seconds=1))
        lock.take(holder("other"), hold.clock(), TTL)
        assert hold.stopped.wait(10)
        assert held.check(hold.clock())
        assert held.status == TAKEN_OVER


def test_a_store_that_is_away_is_retried_and_the_loop_stops_only_once_the_lock_may_have_expired(
    lock: LoopLock,
) -> None:
    hold = Hold(lock, every=100)
    with hold.holding() as held:
        hold.lock.away = True
        hold.clock.jump(timedelta(seconds=200))
        assert not held.check(hold.clock())
        hold.clock.jump(timedelta(seconds=101))
        assert held.check(hold.clock())
        assert held.status == EXPIRED
        assert hold.stopped.is_set()
    assert hold.said == [
        "loop: renewing the store lock failed (StoreUnavailableError); it is tried again",
        hold.said[1],
    ]
    assert "was not renewed before it expired at" in hold.said[1]
    assert len(hold.notices) == 1


def test_a_store_that_comes_back_before_the_expiry_costs_nothing(lock: LoopLock) -> None:
    hold = Hold(lock, every=100)
    with hold.holding() as held:
        hold.lock.away = True
        hold.clock.jump(timedelta(seconds=200))
        assert not held.check(hold.clock())
        hold.lock.away = False
        hold.clock.jump(timedelta(seconds=loop_lock_hold.RETRY_SECONDS))
        assert not held.check(hold.clock())
        assert hold.lock.renewals == 1
    assert [line.split("(")[1].split(")")[0] for line in hold.said] == ["StoreUnavailableError"]


def test_a_store_that_is_away_is_not_asked_again_inside_the_retry_gap(lock: LoopLock) -> None:
    hold = Hold(lock, every=100)
    with hold.holding() as held:
        hold.lock.away = True
        hold.clock.jump(timedelta(seconds=101))
        for _ in range(5):
            held.check(hold.clock())
            hold.clock.jump(timedelta(seconds=1))
        assert hold.lock.attempts == 1
        hold.clock.jump(timedelta(seconds=loop_lock_hold.RETRY_SECONDS))
        held.check(hold.clock())
        assert hold.lock.attempts == 2


def test_each_kind_of_renewal_failure_is_warned_about_once_by_type_name_alone(
    lock: LoopLock,
) -> None:
    hold = Hold(lock, every=100)
    with hold.holding() as held:
        hold.clock.jump(timedelta(seconds=101))
        for error in (
            LoopLockTimeError("secret detail one"),
            LoopLockTimeError("secret detail one"),
            DamagedLoopLockError("secret detail two"),
            LoopLockTimeError("secret detail one"),
        ):
            hold.lock.error = error
            held.check(hold.clock())
            hold.clock.jump(timedelta(seconds=loop_lock_hold.RETRY_SECONDS + 1))
    assert hold.said == [
        "loop: renewing the store lock failed (LoopLockTimeError); it is tried again",
        "loop: renewing the store lock failed (DamagedLoopLockError); it is tried again",
    ]
    assert hold.speakers == [threading.main_thread()] * 2


def test_a_failure_the_timer_meets_is_warned_about_from_the_loops_own_thread(
    lock: LoopLock,
) -> None:
    hold = Hold(lock, every=0.01)
    with hold.holding() as held:
        hold.lock.error = LoopLockTimeError("detail")
        assert hold.lock.tried.wait(10)
        assert hold.said == []
        hold.clock.jump(timedelta(seconds=1))
        held.check(hold.clock())
    assert len(hold.said) == 1
    assert hold.speakers == [threading.main_thread()]


def test_a_damaged_record_is_warned_about_not_hidden(records: Records, lock: LoopLock) -> None:
    hold = Hold(lock, every=100)
    with hold.holding() as held:
        damage(records)
        hold.clock.jump(timedelta(seconds=101))
        held.check(hold.clock())
        assert hold.said == [
            "loop: renewing the store lock failed (DamagedLoopLockError); it is tried again"
        ]
