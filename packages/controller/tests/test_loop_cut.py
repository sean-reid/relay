"""After an interrupt the loop keeps cutting the running steps until they end or the time is up."""

import os
import signal
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from loop_support import Shop, slot_of

from relay_controller import loop_carrying
from relay_controller.admission import Cost
from relay_controller.loop_carrying import Carrying
from relay_controller.slots import Slots


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop_carrying, "CUT_EVERY", 0.05)


def slot(shop: Shop) -> tuple[Carrying, threading.Event]:
    run = shop.records.run(shop.submit("one"))
    slots = Slots()
    release = threading.Event()
    slots.start(run, Cost(1, 1.0, 1), None, lambda: (release.wait(30), run)[1], slot_of(run))
    return Carrying(SimpleNamespace(slots=slots)), release  # type: ignore[arg-type]


def test_a_cut_stops_at_its_deadline_and_keeps_calling_a_remove_that_raises(shop: Shop) -> None:
    carrying, release = slot(shop)
    calls: list[int] = []

    def remove() -> None:
        calls.append(1)
        raise RuntimeError("docker did not answer")

    began = time.monotonic()
    carrying.cut(remove, 0.4)
    assert 0.35 <= time.monotonic() - began < 5
    assert len(calls) >= 3
    release.set()


def test_a_cut_ends_as_soon_as_the_slots_do(shop: Shop) -> None:
    carrying, release = slot(shop)
    carrying.cut(lambda: release.set(), 30.0)
    assert carrying._loop.slots.drain(5.0)


def test_a_further_interrupt_does_not_end_the_cut(shop: Shop) -> None:
    carrying, release = slot(shop)
    calls: list[int] = []

    def remove() -> None:
        calls.append(1)
        if len(calls) < 3:
            raise KeyboardInterrupt
        release.set()

    carrying.cut(remove, 30.0)
    assert len(calls) == 3
    assert carrying._loop.slots.drain(5.0)


def test_a_signal_during_the_cut_does_not_end_it(shop: Shop) -> None:
    def interrupt(number: int, frame: Any) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        carrying, release = slot(shop)
        calls: list[int] = []

        def remove() -> None:
            calls.append(1)
            if len(calls) < 3:
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(1)
            else:
                release.set()

        carrying.cut(remove, 30.0)
        assert len(calls) == 3
        assert carrying._loop.slots.drain(5.0)
    finally:
        signal.signal(signal.SIGINT, previous)
