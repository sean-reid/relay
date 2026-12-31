"""Whether a step may start beside the ones running, and who goes first when it may not."""

import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from relay_controller.admission import (
    DISK_FLOOR,
    UNKNOWN,
    Admission,
    Capacity,
    Cost,
    capacity_of_machine,
    cost_of,
    cost_of_environments,
    shortfall,
)
from relay_controller.environments import ENVIRONMENTS
from relay_controller.sandbox_memory import GIB, MIB, RESERVE, SLOT_MIB, reserve_for

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LIGHT = Cost(2 * GIB, 1.0, GIB)
BIG = Cost(12 * GIB, 2.0, 4 * GIB)
ROOMY = Capacity(16 * GIB, 3.0, 100 * GIB, 4)


def test_lean_weighs_more_than_a_shell_in_every_way() -> None:
    shell, lean = cost_of(ENVIRONMENTS["shell@project"]), cost_of(ENVIRONMENTS["lean@4.36.0"])
    assert lean.memory > shell.memory + 4 * GIB
    assert shell.cpus == lean.cpus == 1.0
    assert lean.disk > shell.disk


def test_two_lean_steps_fit_on_a_two_cpu_sixteen_gib_worker_and_a_third_does_not() -> None:
    capacity = capacity_of_machine(
        2, Path("/"), memory=lambda: 16 * GIB, cpus=lambda: 2, free_disk=lambda path: 100 * GIB
    )()
    lean = cost_of(ENVIRONMENTS["lean@4.36.0"])
    assert shortfall(capacity, [], lean) is None
    assert shortfall(capacity, [lean], lean) is None
    assert shortfall(capacity, [lean, lean], lean) is not None
    roomy = capacity_of_machine(
        3, Path("/"), memory=lambda: 16 * GIB, cpus=lambda: 2, free_disk=lambda path: 100 * GIB
    )()
    assert roomy.count == 3
    assert roomy.cpus >= 3 * lean.cpus
    assert roomy.disk >= 3 * lean.disk
    reason = shortfall(roomy, [lean, lean], lean)
    assert reason is not None
    assert "memory" in reason


def test_a_shell_step_counts_its_limit_its_holder_its_shim_and_its_export() -> None:
    cost = cost_of(ENVIRONMENTS["shell@project"])
    assert cost.memory == 2 * GIB + 128 * MIB + 28 * MIB + 256 * MIB


def test_a_run_weighs_as_its_widest_environment() -> None:
    both = cost_of_environments(["shell@project", "lean@4.36.0"])
    assert both == cost_of(ENVIRONMENTS["lean@4.36.0"])


def test_an_environment_the_table_does_not_know_makes_the_step_run_alone() -> None:
    assert cost_of_environments(["shell@project", "nothing@0"]).alone


def test_a_step_that_fits_every_figure_starts() -> None:
    assert shortfall(ROOMY, [LIGHT], LIGHT) is None


@pytest.mark.parametrize(
    ("capacity", "words"),
    [
        (Capacity(16 * GIB, 3.0, 100 * GIB, 1), "slots"),
        (Capacity(3 * GIB, 3.0, 100 * GIB, 4), "memory"),
        (Capacity(16 * GIB, 1.5, 100 * GIB, 4), "CPUs"),
        (Capacity(16 * GIB, 3.0, 1 * GIB, 4), "disk"),
    ],
)
def test_a_step_that_overruns_one_figure_waits_and_the_reason_names_it(
    capacity: Capacity, words: str
) -> None:
    reason = shortfall(capacity, [LIGHT], LIGHT)
    assert reason is not None
    assert words in reason


def test_a_step_bigger_than_the_whole_machine_starts_when_nothing_runs() -> None:
    tiny = Capacity(GIB, 1.0, GIB, 2)
    assert shortfall(tiny, [], BIG) is None
    assert shortfall(tiny, [LIGHT], BIG) is not None


def test_a_slot_of_one_starts_the_first_step_and_holds_every_other() -> None:
    admission = Admission(lambda: Capacity(64 * GIB, 8.0, 100 * GIB, 1))
    assert admission.decide("a", LIGHT, {}, T0) is None
    assert admission.decide("b", LIGHT, {"a": LIGHT}, T0) is not None


def test_a_big_step_that_waited_a_quarter_hour_holds_back_newer_small_ones() -> None:
    capacity = Capacity(13 * GIB, 3.0, 100 * GIB, 4)
    admission = Admission(lambda: capacity)
    running = {"r1": LIGHT}
    assert admission.decide("big", BIG, running, T0) is not None
    assert admission.decide("small", LIGHT, running, T0 + timedelta(minutes=14)) is None
    admission.decide("big", BIG, running, T0 + timedelta(minutes=14))
    later = T0 + timedelta(minutes=15)
    held = admission.decide("newer", LIGHT, running, later)
    assert held is not None
    assert "waits behind" in held


def test_a_step_that_began_waiting_before_the_big_one_is_not_held_back_by_it() -> None:
    capacity = Capacity(13 * GIB, 3.0, 100 * GIB, 1)
    admission = Admission(lambda: capacity)
    running = {"r1": LIGHT}
    assert admission.decide("old", LIGHT, running, T0) is not None
    assert admission.decide("big", BIG, running, T0 + timedelta(minutes=1)) is not None
    later = T0 + timedelta(minutes=30)
    assert admission.decide("old", LIGHT, {}, later) is None


def test_the_big_step_starts_once_what_ran_has_finished() -> None:
    capacity = Capacity(13 * GIB, 3.0, 100 * GIB, 4)
    admission = Admission(lambda: capacity)
    assert admission.decide("big", BIG, {"r1": LIGHT}, T0) is not None
    later = T0 + timedelta(minutes=20)
    assert admission.decide("small", LIGHT, {"r1": LIGHT}, later) is not None
    assert admission.decide("big", BIG, {}, later) is None
    assert admission.decide("small", LIGHT, {"big": BIG}, later) is not None
    assert "big" not in admission.waiting()


def test_a_step_a_cycle_did_not_ask_about_stops_holding_others_back() -> None:
    capacity = Capacity(13 * GIB, 3.0, 100 * GIB, 4)
    admission = Admission(lambda: capacity)
    running = {"r1": LIGHT}
    admission.begin()
    admission.decide("big", BIG, running, T0)
    admission.end()
    assert set(admission.waiting()) == {"big"}
    later = T0 + timedelta(minutes=20)
    admission.begin()
    admission.end()
    assert set(admission.waiting()) == set()
    admission.begin()
    assert admission.decide("small", LIGHT, running, later) is None
    admission.end()


def test_a_step_that_is_not_known_runs_alone_and_nothing_starts_beside_it() -> None:
    assert shortfall(ROOMY, [], UNKNOWN) is None
    assert shortfall(ROOMY, [LIGHT], UNKNOWN) is not None
    assert shortfall(ROOMY, [UNKNOWN], LIGHT) is not None


def test_the_machine_offers_its_memory_less_a_reserve_that_grows_with_each_slot() -> None:
    capacity = capacity_of_machine(
        3, Path("/"), memory=lambda: 16 * GIB, cpus=lambda: 2, free_disk=lambda path: 50 * GIB
    )()
    assert capacity.memory == 16 * GIB - reserve_for(3)
    assert reserve_for(3) == reserve_for(1) + 2 * SLOT_MIB * MIB
    assert reserve_for(1) == RESERVE
    assert (capacity.cpus, capacity.disk, capacity.count) == (3.0, 40 * GIB, 3)


def test_a_figure_the_machine_does_not_give_is_not_a_limit() -> None:
    capacity = capacity_of_machine(
        2, Path("/"), memory=lambda: None, cpus=lambda: None, free_disk=lambda path: DISK_FLOOR
    )()
    assert (capacity.memory, capacity.cpus, capacity.disk) == (math.inf, math.inf, 0)


def test_a_full_machine_is_said_in_plain_words() -> None:
    full = [
        (Capacity(3 * GIB, 3.0, 100 * GIB, 4), "the machine's memory is all in use"),
        (Capacity(16 * GIB, 1.5, 100 * GIB, 4), "the machine's CPUs are all in use"),
        (Capacity(16 * GIB, 3.0, 1 * GIB, 4), "the machine's free disk is all spoken for"),
    ]
    for capacity, words in full:
        assert shortfall(capacity, [LIGHT], LIGHT) == words
