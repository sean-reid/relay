"""A step's wait for room is counted from its first refusal, across a stop and a restart."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from loop_support import Shop
from slice_support import T0
from slots_support import (
    BIG,
    GIB,
    LIGHT,
    ROOM,
    Gates,
    accepted,
    gated,
    running,
    submit_in_order,
    until,
)

from relay_controller.admission import Capacity, Cost
from relay_controller.heartbeat import Heartbeat
from relay_controller.loop_cost import StepCosts
from relay_domain.runs import RunRecord
from relay_domain.states import RunState

TIGHT = Capacity(13 * GIB, 8.0, 100 * GIB, 4)


def waits_file(shop: Shop) -> Path:
    return shop.root / "loop" / "waiting.json"


def starts(shop: Shop) -> dict[str, datetime]:
    return {
        run_id: datetime.fromisoformat(since)
        for run_id, since in json.loads(waits_file(shop).read_text())["waits"].items()
    }


def sized(monkeypatch: pytest.MonkeyPatch, **costs: object) -> None:
    monkeypatch.setattr(StepCosts, "of", lambda self, run: costs.get(run.run_id, LIGHT))


def refused_first_time(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, datetime]:
    """Run a loop in which `big` waits beside a held `small`, then stop it with `small`
    unfinished. Returns small, big and the start of big's wait."""
    small, big = submit_in_order(shop, "small", "big")
    sized(monkeypatch, **{big: BIG})
    gates = Gates()
    gates.hold(small)
    with running(shop, gates, max_concurrent=4, capacity=lambda: TIGHT):
        assert gates.inside(small)
        assert until(lambda: waits_file(shop).exists() and big in starts(shop))
    assert shop.state(small) is RunState.RUNNING
    return small, big, starts(shop)[big]


def restarted(shop: Shop) -> list[str]:
    """The runs whose attempts a new loop starts, in order, 16 minutes after the first stopped."""
    shop.wall.jump(timedelta(minutes=16))
    gates = Gates()
    assert shop.loop(make_worker=gated(shop, gates), max_concurrent=4, capacity=lambda: TIGHT) == 0
    return gates.entered


def test_a_wait_counts_from_the_first_refusal_after_a_restart(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    small, big, _ = refused_first_time(shop, monkeypatch)
    assert restarted(shop) == [big, small]


def test_a_wait_starts_over_when_the_file_is_not_there(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    small, big, _ = refused_first_time(shop, monkeypatch)
    waits_file(shop).unlink()
    assert restarted(shop) == [small, big]


@pytest.mark.parametrize(
    "text",
    ["{", '{"schema_version": 2, "waits": {}}', '{"waits": {"a": "yesterday"}}', "[]"],
)
def test_a_file_that_cannot_be_read_means_no_waits_and_is_told_once(shop: Shop, text: str) -> None:
    (only,) = submit_in_order(shop, "one")
    waits_file(shop).parent.mkdir(parents=True, exist_ok=True)
    waits_file(shop).write_text(text)
    said: list[str] = []
    assert shop.loop(max_concurrent=2, capacity=lambda: ROOM, say=said.append) == 0
    assert accepted(shop, only)
    assert [line for line in said if "waiting.json" in line] == [
        "loop: waiting.json cannot be read, so waits are counted from now"
    ]


def test_a_start_in_the_future_counts_as_now(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    small, big = submit_in_order(shop, "small", "big")
    sized(monkeypatch, **{big: BIG})
    waits_file(shop).parent.mkdir(parents=True, exist_ok=True)
    later = shop.wall() + timedelta(days=3)
    waits_file(shop).write_text(
        json.dumps({"schema_version": 1, "waits": {big: later.isoformat()}})
    )
    gates = Gates()
    gates.hold(small)
    beats: list[Heartbeat] = []
    with running(shop, gates, max_concurrent=4, capacity=lambda: TIGHT, on_beat=beats.append):
        assert gates.inside(small)
        assert until(lambda: any(beat.waiting for beat in beats))
        wait = next(beat.waiting[0] for beat in beats if beat.waiting)
        assert wait.since <= shop.wall()
        assert starts(shop)[big] <= shop.wall()


def test_a_wait_whose_run_is_gone_is_dropped_by_the_first_cycle(shop: Shop) -> None:
    waits_file(shop).parent.mkdir(parents=True, exist_ok=True)
    gone = shop.wall().isoformat()
    waits_file(shop).write_text(json.dumps({"schema_version": 1, "waits": {"gone": gone}}))
    assert shop.loop(max_concurrent=2, capacity=lambda: ROOM) == 0
    assert starts(shop) == {}


def test_a_loop_that_is_stopped_at_once_keeps_the_waits_it_did_not_ask_about(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, big, first = refused_first_time(shop, monkeypatch)
    assert shop.loop(stop=lambda: True, once=False, max_concurrent=4, capacity=lambda: TIGHT) == 0
    assert starts(shop) == {big: first}


def test_a_write_that_fails_is_told_once_and_the_decisions_stand(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    small, big = submit_in_order(shop, "small", "big")
    sized(monkeypatch, **{big: BIG})
    waits_file(shop).mkdir(parents=True)
    said: list[str] = []
    gates = Gates()
    gates.hold(small)
    beats: list[Heartbeat] = []
    with running(
        shop,
        gates,
        max_concurrent=4,
        capacity=lambda: TIGHT,
        say=said.append,
        on_beat=beats.append,
    ):
        assert gates.inside(small)
        assert until(lambda: any(beat.waiting for beat in beats))
        seen = len(beats)
        assert until(lambda: len(beats) >= seen + 3)
        assert big not in gates.entered
        gates.release(small)
        assert until(lambda: accepted(shop, big))
    assert [line for line in said if "was not saved" in line] == [
        "loop: waiting.json was not saved (IsADirectoryError)"
    ]


def test_the_serial_loop_neither_writes_the_file_nor_reads_it(shop: Shop) -> None:
    (only,) = submit_in_order(shop, "one")
    assert shop.loop() == 0
    assert accepted(shop, only)
    assert not waits_file(shop).exists()
    waits_file(shop).write_text("{")
    said: list[str] = []
    shop.submit("two", at=shop.wall())
    assert shop.loop(say=said.append) == 0
    assert waits_file(shop).read_text() == "{"
    assert not [line for line in said if "waiting.json" in line]


def test_nothing_is_written_while_the_waits_stay_the_same(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    small, big = submit_in_order(shop, "small", "big")
    sized(monkeypatch, **{big: BIG})
    gates = Gates()
    gates.hold(small)
    beats: list[Heartbeat] = []
    with running(shop, gates, max_concurrent=4, capacity=lambda: TIGHT, on_beat=beats.append):
        assert gates.inside(small)
        assert until(lambda: waits_file(shop).exists() and big in starts(shop))
        before = waits_file(shop).stat()
        seen = {beat.cycle for beat in beats}
        assert until(lambda: len({beat.cycle for beat in beats} - seen) >= 4)
        after = waits_file(shop).stat()
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        gates.release(small)


def test_a_loop_stopped_after_its_first_decision_keeps_the_waits_it_had_not_reached(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    small, first, second = submit_in_order(shop, "small", "first", "second")
    sizes = {first: BIG, second: BIG}
    decided: list[str] = []

    def of(self: StepCosts, run: RunRecord) -> Cost:
        decided.append(run.run_id)
        return sizes.get(run.run_id, LIGHT)

    monkeypatch.setattr(StepCosts, "of", of)
    gates = Gates()
    gates.hold(small)
    with running(shop, gates, max_concurrent=4, capacity=lambda: TIGHT):
        assert gates.inside(small)
        assert until(lambda: waits_file(shop).exists() and {first, second} <= set(starts(shop)))
    waiting = starts(shop)
    shop.wall.jump(timedelta(minutes=16))
    shop.submit("early", at=T0 + timedelta(milliseconds=500))
    decided.clear()
    assert (
        shop.loop(stop=lambda: bool(decided), once=False, max_concurrent=4, capacity=lambda: TIGHT)
        == 0
    )
    assert decided
    after = starts(shop)
    assert {run_id: after[run_id] for run_id in (first, second)} == {
        run_id: waiting[run_id] for run_id in (first, second)
    }


def test_a_file_that_cannot_be_read_is_replaced_so_the_next_start_says_nothing(
    shop: Shop,
) -> None:
    submit_in_order(shop, "one")
    waits_file(shop).parent.mkdir(parents=True, exist_ok=True)
    waits_file(shop).write_text("{")
    said: list[str] = []
    assert shop.loop(max_concurrent=2, capacity=lambda: ROOM, say=said.append) == 0
    assert len([line for line in said if "cannot be read" in line]) == 1
    assert starts(shop) == {}
    said.clear()
    assert shop.loop(max_concurrent=2, capacity=lambda: ROOM, say=said.append) == 0
    assert not [line for line in said if "waiting.json" in line]
