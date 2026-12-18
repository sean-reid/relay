"""A run keeps its slot until its result is taken."""

import threading

import pytest
from loop_support import Shop

from relay_controller.admission import Cost
from relay_controller.slots import Slots


def test_a_run_cannot_start_a_second_step_and_stays_in_its_slot_until_reaped(shop: Shop) -> None:
    run = shop.records.run(shop.submit("one"))
    slots = Slots()
    release = threading.Event()
    cost = Cost(1, 1.0, 1)
    slots.start(run, cost, None, lambda: (release.wait(30), run)[1])
    with pytest.raises(RuntimeError):
        slots.start(run, cost, None, lambda: run)
    release.set()
    assert slots.drain(10.0)
    assert run.run_id in slots
    with pytest.raises(RuntimeError):
        slots.start(run, cost, None, lambda: run)
    assert [found.run.run_id for found in slots.reap()] == [run.run_id]
    assert run.run_id not in slots
