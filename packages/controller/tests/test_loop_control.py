"""The loop applies what the owner asks, and holds every run while the store is paused."""

import json
from datetime import timedelta
from typing import Any

import pytest
from loop_support import START, Shop
from slice_support import OWNER, T0

from bundle_fixture import seam
from relay_controller.busy import exclusive
from relay_controller.control import DAMAGED, DAMAGED_STORE
from relay_controller.held import MONTH_ACTOR
from relay_controller.holds import Hold
from relay_controller.local import carry
from relay_controller.loop_control import Owner, control_key
from relay_controller.scripted import ScriptedWorker
from relay_domain.control import Wanted
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_store.local_control import FILE

HOUR = timedelta(hours=1)


def submit_in_order(shop: Shop, *names: str) -> list[str]:
    """Submit one run per name, each a second after the last, so the loop visits them in order."""
    return [shop.submit(name, at=T0 + timedelta(seconds=index)) for index, name in enumerate(names)]


def request(shop: Shop, run_id: str, wanted: Wanted) -> None:
    shop.backend.control.request(run_id, wanted, OWNER, shop.wall())


def hold_store(shop: Shop, paused: bool) -> None:
    shop.backend.control.set_store(paused, OWNER, shop.wall())


def heartbeat(shop: Shop) -> dict[str, Any]:
    beat: dict[str, Any] = json.loads((shop.root / "loop" / "heartbeat.json").read_text())
    return beat


def count_attempts(shop: Shop) -> list[str]:
    seen: list[str] = []

    class Spy(ScriptedWorker):
        def work(self, assignment: Any) -> Any:
            seen.append(assignment.attempt_id)
            return super().work(assignment)

    shop.worker = lambda workspace: Spy(shop.script, workspace.commit_all)  # type: ignore[method-assign]
    return seen


def test_a_restarted_loop_applies_a_request_made_while_it_was_down(shop: Shop) -> None:
    run_id = shop.submit("one")
    request(shop, run_id, Wanted.PAUSED)
    shop.loop()
    assert shop.state(run_id) is RunState.PAUSED
    assert heartbeat(shop)["last"] == f"control {run_id}"
    shop.cycles(5)
    assert shop.state(run_id) is RunState.PAUSED
    assert not shop.records.tasks(run_id)
    request(shop, run_id, Wanted.RUNNING)
    shop.until(lambda: shop.state(run_id) is RunState.COMPLETED_WITH_PR)


def test_a_cancel_ends_one_run_and_the_other_is_published(shop: Shop) -> None:
    gone, other = submit_in_order(shop, "one", "two")
    request(shop, gone, Wanted.CANCELLED)
    shop.until(lambda: shop.state(other) is RunState.COMPLETED_WITH_PR)
    assert shop.state(gone) is RunState.CANCELLED
    assert not shop.pulls(gone)
    assert shop.pushed(gone) is None


def test_a_run_a_manual_controller_holds_is_skipped_until_it_lets_go(shop: Shop) -> None:
    other, held = submit_in_order(shop, "one", "two")
    request(shop, held, Wanted.PAUSED)
    with exclusive(shop.backend.scratch.controller_lock(held), held):
        shop.until(lambda: shop.state(other) is RunState.COMPLETED_WITH_PR)
        assert shop.state(held) is RunState.QUEUED
        assert heartbeat(shop)["last"] == f"skipped {held}, held by another controller"
    shop.loop()
    assert shop.state(held) is RunState.PAUSED


def test_a_damaged_request_is_said_once_the_run_waits_and_the_others_finish(shop: Shop) -> None:
    damaged, other = submit_in_order(shop, "one", "two")
    (shop.root / "runs" / damaged / FILE).write_text("{not json")
    shop.cycles(12)
    assert shop.state(other) is RunState.COMPLETED_WITH_PR
    assert shop.state(damaged) is RunState.QUEUED
    assert [(n.run_id, n.reason) for n in shop.heard.notices] == [(damaged, DAMAGED)]
    (shop.root / "runs" / damaged / FILE).unlink()
    shop.until(lambda: shop.state(damaged) is RunState.COMPLETED_WITH_PR)


def test_a_failing_control_step_backs_off_and_is_told_with_a_fixed_sentence(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, other = submit_in_order(shop, "one", "two")
    request(shop, run_id, Wanted.PAUSED)
    calls: list[str] = []

    def fail(self: Owner, run: RunRecord) -> bool:
        calls.append(run.run_id)
        raise RuntimeError("a path that must not be repeated /private/value")

    monkeypatch.setattr(Owner, "settle", fail)
    shop.loop()
    assert calls == [run_id]
    assert shop.state(other) is RunState.RUNNING
    shop.loop()
    assert calls == [run_id]
    state = json.loads((shop.root / "loop" / "state.json").read_text())
    assert state["runs"][control_key(run_id)]["step"]["count"] == 1
    mine = [n for n in shop.heard.notices if n.run_id == run_id]
    assert len(mine) == 1
    assert "private" not in mine[0].reason
    shop.wall.jump(timedelta(minutes=2))
    shop.loop()
    assert calls == [run_id, run_id]
    assert shop.state(run_id) is RunState.QUEUED


def test_a_paused_store_makes_no_attempts_and_publishes_nothing_for_ten_cycles(
    shop: Shop,
) -> None:
    seen = count_attempts(shop)
    one, two, three = submit_in_order(shop, "one", "two", "three")
    hold_store(shop, True)
    shop.cycles(10)
    assert seen == []
    assert shop.states() == dict.fromkeys((one, two, three), RunState.QUEUED)
    assert not any(shop.records.tasks(run_id) for run_id in (one, two, three))
    assert shop.pulls() == []


def test_a_paused_store_still_applies_a_cancel_and_records_a_pause(shop: Shop) -> None:
    seen = count_attempts(shop)
    one, two, three = submit_in_order(shop, "one", "two", "three")
    hold_store(shop, True)
    request(shop, one, Wanted.CANCELLED)
    request(shop, two, Wanted.PAUSED)
    shop.cycles(10)
    assert shop.states() == {
        one: RunState.CANCELLED,
        two: RunState.PAUSED,
        three: RunState.QUEUED,
    }
    assert seen == []


def test_resuming_the_store_leaves_a_run_paused_on_its_own_paused(shop: Shop) -> None:
    one, two, three = submit_in_order(shop, "one", "two", "three")
    request(shop, two, Wanted.PAUSED)
    hold_store(shop, True)
    request(shop, three, Wanted.CANCELLED)
    shop.cycles(5)
    hold_store(shop, False)
    shop.until(lambda: shop.state(one) is RunState.COMPLETED_WITH_PR)
    assert shop.state(two) is RunState.PAUSED
    assert shop.state(three) is RunState.CANCELLED


def test_a_resume_for_one_run_is_applied_while_the_store_is_paused(shop: Shop) -> None:
    seen = count_attempts(shop)
    run_id = shop.submit("one")
    request(shop, run_id, Wanted.PAUSED)
    shop.loop()
    hold_store(shop, True)
    request(shop, run_id, Wanted.RUNNING)
    shop.cycles(5)
    assert shop.state(run_id) is RunState.QUEUED
    assert seen == []
    hold_store(shop, False)
    shop.until(lambda: shop.state(run_id) is RunState.COMPLETED_WITH_PR)


def test_nothing_is_requested_or_published_while_the_store_is_paused(shop: Shop) -> None:
    shop.loop()
    automatic, asked = submit_in_order(shop, "one", "two")
    for run_id in (automatic, asked):
        shop.wall.jump(timedelta(seconds=5))
        carry(
            *seam(shop.records),
            run_id,
            shop.worker,
            shop.wall,
            scripted=True,
            control=shop.backend.control,
        )
        assert shop.state(run_id) is RunState.PUBLISHING
    shop.records.request_publish(shop.records.run(asked), OWNER, shop.wall())
    hold_store(shop, True)
    shop.cycles(10)
    assert shop.records.publish_request(automatic) is None
    assert shop.pulls() == []
    assert shop.pushed(asked) is None
    hold_store(shop, False)
    shop.until(lambda: shop.state(asked) is RunState.COMPLETED_WITH_PR)
    assert len(shop.pulls(asked)) == 1


def test_a_store_paused_for_the_month_limit_publishes_but_starts_nothing(shop: Shop) -> None:
    shop.loop()
    finished, waiting = submit_in_order(shop, "one", "two")
    shop.wall.jump(timedelta(seconds=5))
    carry(
        *seam(shop.records),
        finished,
        shop.worker,
        shop.wall,
        scripted=True,
        control=shop.backend.control,
    )
    assert shop.state(finished) is RunState.PUBLISHING
    shop.backend.control.set_store(True, MONTH_ACTOR, shop.wall())
    attempts = count_attempts(shop)

    def hold(run: RunRecord, now: Any) -> Hold | None:
        return Hold("the month is spent", now + HOUR) if run.run_id == waiting else None

    shop.until(lambda: shop.state(finished) is RunState.COMPLETED_WITH_PR, before_carry=hold)
    assert attempts == []
    assert shop.state(waiting) is RunState.QUEUED
    assert len(shop.pulls(finished)) == 1


def test_an_owner_pause_on_top_of_the_month_limit_stops_publishing_again(shop: Shop) -> None:
    shop.loop()
    (finished,) = submit_in_order(shop, "one")
    carry(
        *seam(shop.records),
        finished,
        shop.worker,
        shop.wall,
        scripted=True,
        control=shop.backend.control,
    )
    shop.backend.control.set_store(True, MONTH_ACTOR, shop.wall())
    hold_store(shop, True)
    assert shop.backend.control.store_control().changed_by == OWNER
    shop.cycles(10)
    assert shop.records.publish_request(finished) is None
    assert shop.pulls() == []


def test_a_pause_that_starts_during_a_carry_stops_the_publish_request_in_the_same_cycle(
    shop: Shop,
) -> None:
    shop.loop()
    first = shop.submit("one", at=START - HOUR)
    second = shop.submit("two", at=START - HOUR + timedelta(seconds=1))
    carry(
        *seam(shop.records),
        second,
        shop.worker,
        shop.wall,
        scripted=True,
        control=shop.backend.control,
    )
    assert shop.state(second) is RunState.PUBLISHING

    class Pausing(ScriptedWorker):
        def work(self, assignment: Any) -> Any:
            hold_store(shop, True)
            return super().work(assignment)

    shop.loop(make_worker=lambda workspace: Pausing(shop.script, workspace.commit_all))
    assert shop.state(first) is RunState.RUNNING
    assert shop.state(second) is RunState.PUBLISHING
    assert shop.records.publish_request(second) is None
    assert shop.pulls() == []
    hold_store(shop, False)
    shop.until(lambda: shop.state(second) is RunState.COMPLETED_WITH_PR)


def test_a_deadline_does_not_run_while_the_store_is_paused_and_moves_by_the_pause(
    shop: Shop,
) -> None:
    def short(run: dict[str, Any]) -> None:
        run["execution"].update(deadline_hours=2, max_infrastructure_retries=2)

    run_id = shop.submit("one", short)
    hold_store(shop, True)
    shop.cycles(3)
    shop.wall.jump(timedelta(hours=10))
    shop.cycles(3)
    assert shop.state(run_id) is RunState.QUEUED
    assert not any(t.state is TaskState.CANCELLED for t in shop.records.tasks(run_id))
    hold_store(shop, False)
    shop.until(lambda: shop.state(run_id) is RunState.COMPLETED_WITH_PR)
    assert shop.wall() > START + timedelta(hours=10)


def test_the_store_switch_is_read_once_a_cycle_whatever_the_number_of_runs(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("one", "two", "three"):
        shop.submit(name)
    hold_store(shop, True)
    real = shop.backend.control.store_control
    reads: list[int] = []

    def counted() -> Any:
        reads.append(1)
        return real()

    monkeypatch.setattr(shop.backend.control, "store_control", counted)
    shop.cycles(4)
    assert len(reads) == 4


def test_a_damaged_store_switch_holds_every_run_and_is_said_once(shop: Shop) -> None:
    one, two = shop.submit("one"), shop.submit("two")
    request(shop, two, Wanted.CANCELLED)
    (shop.root / FILE).write_text("{not json")
    shop.cycles(5)
    assert shop.states() == {one: RunState.QUEUED, two: RunState.CANCELLED}
    assert [(n.run_id, n.reason) for n in shop.heard.notices] == [("", DAMAGED_STORE)]
    (shop.root / FILE).unlink()
    shop.until(lambda: shop.state(one) is RunState.COMPLETED_WITH_PR)
