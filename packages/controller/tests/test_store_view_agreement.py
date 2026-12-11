"""The view of the store alone against real loop cycles: it says work whenever the loop does."""

from datetime import timedelta
from typing import Any

import pytest
from due_support import (
    CRASH,
    DAY,
    ShopProbe,
    agree,
    fast_deadline,
    month_hook,
    on_request,
    patient,
    request,
    submit_in_order,
)
from fake_github import Reply
from held_out_support import submit_held_out
from loop_support import Shop
from question_support import ASK
from slice_support import GOOD, OWNER, T0, altered
from store_view_support import Agreement

from bundle_fixture import seam
from relay_controller.held import MONTH_ACTOR
from relay_controller.local import carry
from relay_domain.control import Wanted
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import TaskRecord
from relay_domain.work import Why, month_end


@pytest.fixture
def probe(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> ShopProbe:
    found = ShopProbe(shop=shop)
    found.install(monkeypatch)
    return found


@pytest.fixture
def agreement(probe: ShopProbe) -> Agreement:
    found = Agreement(probe)
    probe.watchers.append(found)
    return found


def after(count: int) -> Any:
    ticks = [0]

    def ready() -> bool:
        ticks[0] += 1
        return ticks[0] >= count

    return ready


def test_a_run_from_submission_to_a_pull_request(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    run = shop.submit("one")
    agree(probe.run(14))
    assert shop.state(run) is RunState.COMPLETED_WITH_PR
    assert {each.store.why for each in agreement.compared} >= {Why.WORK, Why.NONE}
    assert agreement.reasons() == set()


def test_a_question_waits_for_the_owner_and_the_answer_is_work(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    run = shop.submit("asks")
    shop.script = altered(api=(ASK, *GOOD.tasks["api"]))

    def answer() -> None:
        (question,) = [q for q in shop.records.questions(run) if q.pending]
        shop.records.answer_question(question, "The check", OWNER, shop.wall())

    waited = [0]

    def after_three_waits() -> bool:
        if shop.state(run) is RunState.NEEDS_INPUT:
            waited[0] += 1
        return waited[0] >= 4

    probe.actions.append((after_three_waits, answer))
    agree(probe.run(16))
    assert shop.state(run) is RunState.COMPLETED_WITH_PR
    assert any(each.store.why is Why.OWNER for each in agreement.compared)
    assert agreement.reasons() == set()


def test_tasks_backing_off_and_a_run_past_its_deadline(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    run = shop.submit("stuck", fast_deadline)
    shop.script = altered(api=(CRASH,) * 8, cli=(CRASH,) * 8)
    agree(probe.run(40, interval=DAY))
    assert shop.state(run) in (RunState.FAILED, RunState.INCOMPLETE)
    assert agreement.reasons() == {"idle until"}


def test_a_task_that_crashes_once_is_carried_again_when_its_backoff_ends(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    shop.submit("slow", patient)
    shop.script = altered(api=(CRASH, *GOOD.tasks["api"]))
    agree(probe.run(10))
    assert agreement.reasons() == {"idle until"}


def test_a_run_whose_step_raises_waits_for_its_backoff(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    submit_held_out(shop.repo, shop.records)
    agree(probe.run(8, scripted=False))
    assert agreement.reasons() == {"step backoff"}


def test_a_rate_limited_publish_wakes_the_store_view_before_the_loops_retry_time(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    run = shop.submit("limited")
    shop.github.deny.append(Reply(403, "API rate limit exceeded", {"Retry-After": "900"}))
    agree(probe.run(14, interval=3600.0))
    assert shop.state(run) is RunState.COMPLETED_WITH_PR
    earlier = [
        each
        for each in agreement.compared
        if each.store.at and each.loop.at and each.store.at < each.loop.at
    ]
    assert earlier
    assert {each.loop.why for each in earlier} == {Why.RETRY}
    assert agreement.reasons() == set()


def test_an_on_request_run_waits_for_the_owner_and_the_request_is_work(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    run = shop.submit("asks first", on_request)
    asked = [0]

    def after_waiting() -> bool:
        if shop.state(run) is RunState.PUBLISHING:
            asked[0] += 1
        return asked[0] >= 3

    probe.actions.append(
        (
            after_waiting,
            lambda: shop.records.request_publish(shop.records.run(run), OWNER, shop.wall()),
        )
    )
    agree(probe.run(14))
    assert shop.state(run) is RunState.COMPLETED_WITH_PR
    assert any(each.store.why is Why.OWNER for each in agreement.compared)
    assert agreement.reasons() == set()


def test_a_paused_run_and_a_paused_store_wait_for_the_owner(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    held, other = submit_in_order(shop, "one", "two")
    ticks = [0]

    def later(count: int) -> Any:
        def ready() -> bool:
            ticks[0] += 1
            return ticks[0] >= count

        return ready

    probe.actions += [
        (later(1), lambda: request(shop, held, Wanted.PAUSED)),
        (later(5), lambda: shop.backend.control.set_store(True, OWNER, shop.wall())),
        (later(9), lambda: shop.backend.control.set_store(False, OWNER, shop.wall())),
        (later(12), lambda: request(shop, held, Wanted.RUNNING)),
    ]
    agree(probe.run(26))
    assert shop.state(other) is RunState.COMPLETED_WITH_PR
    assert shop.state(held) is RunState.COMPLETED_WITH_PR
    assert any(each.store.why is Why.OWNER for each in agreement.compared)
    assert agreement.reasons() == set()


def test_a_store_held_for_the_month_publishes_but_starts_nothing(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    shop.loop()
    finished = shop.submit("one", at=T0)
    waiting = shop.submit("two", patient, at=T0 + timedelta(seconds=1))
    shop.wall.jump(timedelta(seconds=5))
    carry(*seam(shop.records), finished, shop.worker, shop.wall, scripted=True)
    assert shop.state(finished) is RunState.PUBLISHING
    shop.backend.control.set_store(True, MONTH_ACTOR, shop.wall())
    probe.log.clear()
    probe.actions.append(
        (
            lambda: shop.state(finished) is RunState.COMPLETED_WITH_PR and len(probe.log) > 6,
            lambda: shop.backend.control.set_store(False, MONTH_ACTOR, shop.wall()),
        )
    )
    agree(probe.run(14, interval=DAY, before_carry=month_hook(shop)))
    assert shop.state(waiting) is RunState.COMPLETED_WITH_PR
    assert {each.store.why for each in agreement.compared} >= {Why.MONTH, Why.WORK}
    assert agreement.reasons() == set()


def test_a_store_held_for_the_month_wakes_a_queued_run_at_the_months_end(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    run = shop.submit("waits", fast_deadline)
    shop.backend.control.set_store(True, MONTH_ACTOR, shop.wall())
    agree(probe.run(5, interval=DAY, before_carry=month_hook(shop)))
    assert {each.store.at for each in agreement.compared} == {month_end(shop.wall())}
    assert {each.store.why for each in agreement.compared} == {Why.MONTH}
    assert shop.state(run) is RunState.QUEUED


def test_a_run_past_its_deadline_when_the_month_hold_began_is_work(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    run = shop.submit("late", fast_deadline)
    shop.wall.jump(timedelta(hours=3))
    shop.backend.control.set_store(True, MONTH_ACTOR, shop.wall())
    agree(probe.run(3, interval=DAY, before_carry=month_hook(shop)))
    assert agreement.seen[0].views[0].view.stop_due
    assert agreement.compared[0].loop.now
    assert agreement.compared[0].store.now
    assert shop.state(run) is not RunState.QUEUED
    assert agreement.reasons() == set()


def test_a_deadline_that_falls_inside_the_month_hold_is_not_work(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    run = shop.submit("waits", fast_deadline)
    shop.backend.control.set_store(True, MONTH_ACTOR, shop.wall())
    shop.wall.jump(timedelta(hours=3))
    agree(probe.run(3, interval=DAY, before_carry=month_hook(shop)))
    assert not agreement.seen[0].views[0].view.stop_due
    assert {each.store.why for each in agreement.compared} == {Why.MONTH}
    assert shop.state(run) is RunState.QUEUED


def test_a_damaged_run_control_is_reported_and_a_damaged_store_control_holds_runs(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    broken, other = submit_in_order(shop, "one", "two")
    request(shop, broken, Wanted.PAUSED)
    (shop.records._run_directory(broken) / "control.json").write_text("{not json")

    def damage_store() -> None:
        (shop.records.root / "control.json").write_text("{not json")

    probe.actions.append((after(6), damage_store))
    probe.run(10)
    assert shop.state(other) is RunState.COMPLETED_WITH_PR
    assert shop.state(broken) is RunState.QUEUED
    assert all(found.damaged == (broken,) for found in agreement.seen[:4])
    assert all(each.store.now for each in agreement.compared[-4:])
    assert agreement.reasons() == {"damaged run"}


def test_a_run_record_that_does_not_load_is_reported_and_counts_as_work(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    broken, _ = submit_in_order(shop, "one", "two")
    shop.backend.control.set_store(True, OWNER, shop.wall())
    (shop.records._run_directory(broken) / "run.json").write_text("{not json")
    probe.run(3)
    assert agreement.reasons() == {"damaged run"}
    assert all(found.damaged == (broken,) for found in agreement.seen)
    assert not any(found.complete for found in agreement.seen)
    assert all(each.store.now for each in agreement.compared)


def test_a_blocked_task_with_no_question_is_work_until_the_loop_writes_the_question(
    shop: Shop, probe: ShopProbe, agreement: Agreement
) -> None:
    run = shop.submit("blocked")
    records = shop.records
    at = shop.wall()

    def move(record: Any, target: Any) -> Any:
        return records.advance(record, target, actor=OWNER, at=at, rationale="set up")

    waiting = move(move(records.run(run), RunState.RUNNING), RunState.NEEDS_INPUT)
    task = TaskRecord(
        schema_version="1.0",
        run_id=run,
        task_id="api",
        input_revision=waiting.input_revision,
        state=TaskState.PENDING,
        version=0,
        updated_at=at,
    )
    records.create(task)
    move(move(task, TaskState.READY), TaskState.BLOCKED)
    assert records.questions(run) == ()
    probe.run(4)
    first = agreement.compared[0]
    assert first.store.now
    assert not first.loop.now
    assert first.explained == ("unwritten question",)
    assert [q.task_id for q in records.questions(run) if q.pending] == ["api"]
    assert not any(each.store.now for each in agreement.compared[2:])
    assert agreement.reasons() == {"unwritten question"}
