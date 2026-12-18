"""How far provider rate limits lower the number of slots, and how it climbs back."""

from datetime import UTC, datetime

from relay_controller.admission import Admission, Capacity, Cost
from relay_controller.sandbox_memory import GIB
from relay_controller.slot_ceiling import CLIMB_AFTER, SlotCeiling

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LIGHT = Cost(2 * GIB, 1.0, GIB)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_it_starts_at_the_limit() -> None:
    assert SlotCeiling(4, Clock()).value == 4


def test_each_rate_limit_lowers_it_by_one_and_never_below_one() -> None:
    ceiling = SlotCeiling(3, Clock())
    ceiling.limited()
    assert ceiling.value == 2
    ceiling.limited()
    ceiling.limited()
    ceiling.limited()
    assert ceiling.value == 1


def test_it_climbs_one_slot_for_each_quiet_stretch() -> None:
    clock = Clock()
    ceiling = SlotCeiling(4, clock)
    for _ in range(3):
        ceiling.limited()
    clock.now += CLIMB_AFTER - 1
    assert ceiling.value == 1
    clock.now += 1
    assert ceiling.value == 2
    clock.now += CLIMB_AFTER
    assert ceiling.value == 3


def test_a_rate_limit_restarts_the_stretch() -> None:
    clock = Clock()
    ceiling = SlotCeiling(4, clock)
    ceiling.limited()
    clock.now += CLIMB_AFTER - 1
    ceiling.limited()
    clock.now += CLIMB_AFTER - 1
    assert ceiling.value == 2
    clock.now += 1
    assert ceiling.value == 3


def test_it_never_climbs_above_the_limit() -> None:
    clock = Clock()
    ceiling = SlotCeiling(2, clock)
    ceiling.limited()
    clock.now += 100 * CLIMB_AFTER
    assert ceiling.value == 2
    ceiling.limited()
    assert ceiling.value == 1


def test_admission_refuses_a_second_slot_while_the_ceiling_is_one() -> None:
    clock = Clock()
    ceiling = SlotCeiling(2, clock)
    admission = Admission(
        lambda: Capacity(64 * GIB, 8.0, 100 * GIB, 2), ceiling=lambda: ceiling.value
    )
    assert admission.decide("b", LIGHT, {"a": LIGHT}, T0) is None
    ceiling.limited()
    reason = admission.decide("b", LIGHT, {"a": LIGHT}, T0)
    assert reason is not None
    assert "1 slots" in reason
    clock.now += CLIMB_AFTER
    assert admission.decide("b", LIGHT, {"a": LIGHT}, T0) is None
