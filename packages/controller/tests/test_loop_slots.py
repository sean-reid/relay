"""The loop hands each run's attempt to a slot of its own, so runs move at the same time and the
loop thread stays free for cancels and the rest."""

import threading
import time
from datetime import timedelta
from typing import Any

import pytest
from loop_support import START, Shop
from slice_support import OWNER
from slots_support import (
    BIG,
    GIB,
    LIGHT,
    LIMIT,
    ROOM,
    Gated,
    Gates,
    accepted,
    gated,
    running,
    submit_in_order,
    until,
)

import relay_controller.loop as loop_module
from relay_controller import orphans
from relay_controller.admission import Capacity
from relay_controller.heartbeat import Heartbeat
from relay_controller.heartbeat_limits import CarryLimits
from relay_controller.local import carry
from relay_controller.loop_cost import StepCosts
from relay_controller.orphans import Swept, sweep
from relay_controller.sandbox_labels import ATTEMPT, label_options
from relay_domain.control import Wanted
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, RunState


def test_two_runs_attempts_overlap(shop: Shop) -> None:
    first, second = submit_in_order(shop, "one", "two")
    gates = Gates()
    barrier = threading.Barrier(2, timeout=LIMIT)

    class Meeting(Gated):
        def work(self, assignment: Any) -> Any:
            barrier.wait()
            gates.met += 1
            return super().work(assignment)

    status = shop.loop(
        make_worker=lambda workspace: Meeting(workspace, shop, gates),
        max_concurrent=2,
        capacity=lambda: ROOM,
    )
    assert status == 0
    assert gates.met == 2
    assert sorted(gates.entered) == sorted([first, second])
    for run_id in (first, second):
        assert shop.records.attempts(run_id, "api")[-1].state is AttemptState.ACCEPTED
    assert threading.current_thread().name not in gates.threads.values()


def test_one_slot_carries_each_run_in_the_loop_thread_one_after_another(shop: Shop) -> None:
    first, second = submit_in_order(shop, "one", "two")
    gates = Gates()
    assert shop.loop(make_worker=gated(shop, gates), max_concurrent=1) == 0
    assert gates.entered == [first, second]
    assert gates.peak == 1
    assert set(gates.threads.values()) == {threading.current_thread().name}


def test_a_step_that_does_not_fit_waits_for_the_running_one_to_end(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = submit_in_order(shop, "one", "two")
    monkeypatch.setattr(StepCosts, "of", lambda self, run: BIG)
    gates = Gates()
    gates.hold(first)
    short = Capacity(8 * GIB, 8.0, 100 * GIB, 4)
    with running(shop, gates, max_concurrent=4, capacity=lambda: short):
        assert gates.inside(first)
        assert not until(lambda: second in gates.entered, 1.5)
        gates.release(first)
        assert gates.inside(second)
    assert gates.peak == 1


def test_a_cancel_is_answered_while_other_runs_attempts_run(shop: Shop) -> None:
    first, second, third = submit_in_order(shop, "one", "two", "three")
    gates = Gates()
    gates.hold(first, second)
    with running(shop, gates, max_concurrent=2, capacity=lambda: ROOM):
        assert gates.inside(first)
        assert gates.inside(second)
        shop.backend.control.request(third, Wanted.CANCELLED, OWNER, shop.wall())
        assert until(lambda: shop.state(third) is RunState.CANCELLED)
        assert third not in gates.entered
        assert shop.state(first) is RunState.RUNNING
        gates.release(first, second)
        assert until(lambda: accepted(shop, first) and accepted(shop, second))
    assert gates.peak == 2


def test_a_big_step_that_waited_a_quarter_hour_goes_before_a_newer_small_one(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    small, big = submit_in_order(shop, "small", "big")
    sizes = {small: LIGHT, big: BIG}
    monkeypatch.setattr(StepCosts, "of", lambda self, run: sizes.get(run.run_id, LIGHT))
    gates = Gates()
    gates.hold(small)
    tight = Capacity(13 * GIB, 8.0, 100 * GIB, 4)
    with running(shop, gates, max_concurrent=4, capacity=lambda: tight):
        assert gates.inside(small)
        assert not until(lambda: big in gates.entered, 1.0)
        shop.wall.jump(timedelta(minutes=16))
        (newer,) = [shop.submit("newer", at=shop.wall())]
        sizes[newer] = LIGHT
        assert not until(lambda: newer in gates.entered, 2.5)
        gates.release(small)
        assert gates.inside(big)
        assert gates.inside(newer)
    assert list(dict.fromkeys(gates.entered)) == [small, big, newer]


def test_a_stop_waits_for_every_running_attempt(shop: Shop) -> None:
    first, second = submit_in_order(shop, "one", "two")
    gates = Gates()
    gates.hold(first, second)
    stopped = threading.Event()
    status: list[int] = []

    def work() -> None:
        status.append(
            shop.loop(
                stop=stopped.is_set,
                once=False,
                make_worker=gated(shop, gates),
                max_concurrent=2,
                capacity=lambda: ROOM,
            )
        )

    thread = threading.Thread(target=work)
    thread.start()
    assert gates.inside(first)
    assert gates.inside(second)
    stopped.set()
    thread.join(2.0)
    assert thread.is_alive()
    gates.release(first, second)
    thread.join(LIMIT)
    assert status == [0]
    for run_id in (first, second):
        assert [a.state for a in shop.records.attempts(run_id, "api")] == [AttemptState.ACCEPTED]


def test_a_step_that_raises_backs_off_its_run_and_the_others_go_on(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken, sound = submit_in_order(shop, "broken", "sound")
    real = carry

    def failing(
        records: Any, inputs: Any, scratch: Any, run_id: str, *rest: Any, **more: Any
    ) -> RunRecord:
        if run_id == broken:
            raise RuntimeError("a bug in the step")
        return real(records, inputs, scratch, run_id, *rest, **more)

    monkeypatch.setattr(loop_module, "carry", failing)
    said: list[str] = []
    gates = Gates()
    status = shop.loop(
        make_worker=gated(shop, gates),
        max_concurrent=2,
        capacity=lambda: ROOM,
        say=said.append,
    )
    assert status == 0
    assert gates.entered == [sound]
    assert any(f"run {broken} failed 1 times" in line for line in said)


def test_a_run_with_a_step_running_is_not_visited_again(shop: Shop) -> None:
    (only,) = submit_in_order(shop, "one")
    gates = Gates()
    gates.hold(only)
    with running(shop, gates, max_concurrent=2, capacity=lambda: ROOM):
        assert gates.inside(only)
        shop.backend.control.request(only, Wanted.PAUSED, OWNER, shop.wall())
        assert not until(lambda: shop.state(only) is RunState.PAUSED, 1.5)
        gates.release(only)
        assert until(lambda: shop.state(only) is RunState.PAUSED)
    assert gates.entered == [only]


def test_a_step_that_is_paused_after_waiting_does_not_hold_back_newer_runs(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    small, big = submit_in_order(shop, "small", "big")
    sizes = {small: LIGHT, big: BIG}
    monkeypatch.setattr(StepCosts, "of", lambda self, run: sizes.get(run.run_id, LIGHT))
    gates = Gates()
    gates.hold(small)
    tight = Capacity(13 * GIB, 8.0, 100 * GIB, 4)
    with running(shop, gates, max_concurrent=4, capacity=lambda: tight):
        assert gates.inside(small)
        assert not until(lambda: big in gates.entered, 1.0)
        shop.backend.control.request(big, Wanted.PAUSED, OWNER, shop.wall())
        assert until(lambda: shop.state(big) is RunState.PAUSED)
        shop.wall.jump(timedelta(minutes=16))
        newer = shop.submit("newer", at=shop.wall())
        assert gates.inside(newer)
        assert gates.peak_by_run[small] == 1
        assert gates.entered.count(small) == 1
        gates.release(small)
    assert big not in gates.entered


def test_the_sweep_leaves_what_a_step_created_outside_any_attempt(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    (only,) = submit_in_order(shop, "one")
    store, instance = "a" * 16, "1" * 32
    held: dict[str, str] = {}
    removed: list[str] = []

    def docker(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "ps" and "--format" in args:
            return "\n".join(
                f"{name}\tcreated\t{store}\t{instance}\t{attempt}" for name, attempt in held.items()
            )
        if args[:3] == ("rm", "--force", "--volumes"):
            removed.append(args[-1])
            return args[-1]
        return ""

    monkeypatch.setattr(orphans, "docker", docker)
    swept: list[Swept] = []
    real = carry

    def installing(
        records: Any, inputs: Any, scratch: Any, run_id: str, *rest: Any, **more: Any
    ) -> RunRecord:
        labels = label_options({})
        held["dependency-install"] = next(
            labels[i + 1].split("=", 1)[1]
            for i in range(len(labels) - 1)
            if labels[i + 1].startswith(f"{ATTEMPT}=")
        )
        swept.append(sweep(store, instance, all_states=False))
        return real(records, inputs, scratch, run_id, *rest, **more)

    monkeypatch.setattr(loop_module, "carry", installing)
    gates = Gates()
    assert shop.loop(make_worker=gated(shop, gates), max_concurrent=2, capacity=lambda: ROOM) == 0
    assert removed == []
    assert swept[0].containers == 0
    assert gates.entered == [only]


def test_a_run_with_a_step_in_a_slot_is_not_started_again_whatever_the_clock_does(
    shop: Shop,
) -> None:
    (only,) = submit_in_order(shop, "one")
    gates = Gates()
    gates.hold(only)
    with running(shop, gates, max_concurrent=4, capacity=lambda: ROOM):
        assert gates.inside(only)
        for _ in range(5):
            shop.wall.jump(timedelta(days=30))
            time.sleep(0.3)
        assert gates.entered == [only]
        assert gates.peak_by_run[only] == 1
        gates.release(only)


def test_the_heartbeat_lists_each_running_slot_with_its_start_and_limit(shop: Shop) -> None:
    first, second = submit_in_order(shop, "one", "two")
    gates = Gates()
    gates.hold(first, second)
    beats: list[Heartbeat] = []
    limits = CarryLimits(shop.backend.inputs)
    with running(shop, gates, max_concurrent=2, capacity=lambda: ROOM, on_beat=beats.append):
        assert gates.inside(first)
        assert gates.inside(second)
        assert until(lambda: any(len(beat.slots) == 2 for beat in beats))
        both = next(beat for beat in beats if len(beat.slots) == 2)
        assert {slot.run_id for slot in both.slots} == {first, second}
        for slot in both.slots:
            assert slot.step == "carry"
            assert slot.started_at == START
            assert slot.limit_seconds == limits.of(shop.records.run(slot.run_id))
        gates.release(first, second)
        assert until(lambda: bool(beats) and beats[-1].slots == ())


def test_a_run_refused_a_slot_is_listed_as_waiting_until_it_starts(shop: Shop) -> None:
    first, second, third, fourth = submit_in_order(shop, "one", "two", "three", "four")
    gates = Gates()
    gates.hold(first, second)
    beats: list[Heartbeat] = []
    with running(shop, gates, max_concurrent=2, capacity=lambda: ROOM, on_beat=beats.append):
        assert gates.inside(first)
        assert gates.inside(second)

        def both_wait() -> bool:
            return any(len(beat.waiting) == 2 for beat in beats)

        assert until(both_wait)
        line = next(beat for beat in reversed(beats) if len(beat.waiting) == 2)
        assert {wait.run_id for wait in line.waiting} == {third, fourth}
        assert [wait.reason for wait in line.waiting] == [
            "waiting for a slot: 2 running, none ahead",
            "waiting for a slot: 2 running, 1 ahead",
        ]
        gates.release(first, second)
        assert until(lambda: accepted(shop, third) and accepted(shop, fourth))
        assert until(lambda: bool(beats) and beats[-1].waiting == ())


def test_a_run_paused_while_it_waits_leaves_the_waiting_list(shop: Shop) -> None:
    first, second, third = submit_in_order(shop, "one", "two", "three")
    gates = Gates()
    gates.hold(first, second)
    beats: list[Heartbeat] = []
    with running(shop, gates, max_concurrent=2, capacity=lambda: ROOM, on_beat=beats.append):
        assert gates.inside(first)
        assert gates.inside(second)
        assert until(lambda: any([w.run_id for w in beat.waiting] == [third] for beat in beats))
        shop.backend.control.request(third, Wanted.PAUSED, OWNER, shop.wall())
        assert until(lambda: bool(beats) and beats[-1].waiting == ())
        assert beats[-1].slots != ()
