"""The idle exit waits for every slot, even one whose run is no longer listed."""

import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from loop_support import Shop, slot_of

from relay_controller.admission import Cost
from relay_controller.idling import IdleExit, Idling, Sleeping
from relay_controller.loop_carrying import Carrying
from relay_controller.loop_cycle import Cycle
from relay_controller.slots import Slots
from relay_domain.work import Due, Why

NOW = datetime(2026, 12, 1, tzinfo=UTC)


class Beacons:
    def between(self, cycle: int, last: str) -> None:
        pass


def loop_with(slots: Slots) -> Any:
    loop = SimpleNamespace(
        slots=slots,
        cycles=1,
        last="",
        beacon=Beacons(),
        clock=lambda: NOW,
        due=lambda cycle: Due(False, None, Why.NONE),
        telling=SimpleNamespace(settled=lambda: True),
    )
    loop.carrying = Carrying(loop)  # type: ignore[arg-type]
    return loop


def test_a_slot_still_running_keeps_the_loop_from_leaving_idle(shop: Shop) -> None:
    run = shop.records.run(shop.submit("one"))
    slots = Slots()
    release = threading.Event()
    slots.start(run, Cost(1, 1.0, 1), None, lambda: (release.wait(30), run)[1], slot_of(run))
    seconds = iter(range(0, 10_000, 100))
    config = IdleExit(0.0, 0.0, 0.0, lambda: None, lambda sleeping, at: None)
    idling = Idling(config, lambda: float(next(seconds)), lambda line: None)
    loop = loop_with(slots)
    quiet = Cycle(live=set(), listed=True)
    for _ in range(3):
        found, sleeping = idling.check(loop, quiet)
        assert (found, sleeping) == (quiet, None)
    release.set()


def test_leaving_idle_takes_the_slots_first() -> None:
    slots = Slots()
    loop = loop_with(slots)
    loop.state = SimpleNamespace(step_ok=lambda run_id: None)
    left: list[str] = []
    config = IdleExit(0.0, 0.0, 0.0, lambda: left.append("flush"), lambda sleeping, at: None)
    loop.beacon = SimpleNamespace(
        between=lambda cycle, last: left.append("drained"),
        stopped=lambda cycle, last, idle=False: left.append("stopped"),
    )
    status = Idling(config, lambda: 0.0, lambda line: None).leave(loop, Sleeping(None, NOW, (), 0))
    assert status == 10
    assert left[:2] == ["drained", "flush"]
