"""A run keeps its slot until its result is taken."""

import threading

import pytest
from loop_support import Shop, slot_of

from relay_controller.admission import Cost
from relay_controller.slots import Slots


def test_a_run_cannot_start_a_second_step_and_stays_in_its_slot_until_reaped(shop: Shop) -> None:
    run = shop.records.run(shop.submit("one"))
    slots = Slots()
    release = threading.Event()
    cost = Cost(1, 1.0, 1)
    slots.start(run, cost, None, lambda: (release.wait(30), run)[1], slot_of(run))
    with pytest.raises(RuntimeError):
        slots.start(run, cost, None, lambda: run, slot_of(run))
    release.set()
    assert slots.drain(10.0)
    assert run.run_id in slots
    with pytest.raises(RuntimeError):
        slots.start(run, cost, None, lambda: run, slot_of(run))
    assert [found.run.run_id for found in slots.reap()] == [run.run_id]
    assert run.run_id not in slots


def test_running_lists_the_steps_whose_threads_still_run(shop: Shop) -> None:
    run = shop.records.run(shop.submit("one"))
    slots = Slots()
    release = threading.Event()
    slots.start(run, Cost(1, 1.0, 1), None, lambda: (release.wait(30), run)[1], slot_of(run))
    assert [slot.run_id for slot in slots.running()] == [run.run_id]
    release.set()
    assert slots.drain(10.0)
    assert slots.running() == ()
    slots.reap()
