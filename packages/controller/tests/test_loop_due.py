"""`next_work` against real loop cycles: it says work exactly when the next cycle takes a step."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from due_support import ShopProbe, agree
from fake_github import Reply
from held_out_support import submit_held_out
from loop_support import Shop
from question_support import ASK
from slice_support import GOOD, OWNER, T0, altered

from bundle_fixture import seam
from relay_controller.held import MONTH_ACTOR
from relay_controller.holds import Hold
from relay_controller.local import carry
from relay_controller.loop_view import Viewer
from relay_controller.scripted import Step
from relay_domain.control import Wanted
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.work import Due, Why, month_end

CRASH = Step(crash=True)
DAY = 86400.0


def fast_deadline(run: dict[str, Any]) -> None:
    run["execution"].update(deadline_hours=2, max_infrastructure_retries=2)


def patient(run: dict[str, Any]) -> None:
    run["execution"].update(deadline_hours=720, max_infrastructure_retries=2)


def on_request(run: dict[str, Any]) -> None:
    run["policy"]["publication"] = "on_request"


def submit_in_order(shop: Shop, *names: str) -> list[str]:
    return [shop.submit(name, at=T0 + timedelta(seconds=index)) for index, name in enumerate(names)]


def request(shop: Shop, run_id: str, wanted: Wanted) -> None:
    shop.backend.control.request(run_id, wanted, OWNER, shop.wall())


@pytest.fixture
def probe(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> ShopProbe:
    found = ShopProbe(shop=shop)
    found.install(monkeypatch)
    return found


def in_state(shop: Shop, run_id: str, state: RunState) -> Any:
    return lambda: shop.state(run_id) is state


def test_a_run_from_submission_to_a_pull_request(shop: Shop, probe: ShopProbe) -> None:
    run = shop.submit("one")
    agree(probe.run(14))
    assert shop.state(run) is RunState.COMPLETED_WITH_PR
    assert {"work", "none"} <= probe.reasons()


def test_a_question_waits_for_the_owner_and_the_answer_is_work(
    shop: Shop, probe: ShopProbe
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
    log = probe.run(16)
    agree(log)
    assert "owner" in probe.reasons()
    assert shop.state(run) is RunState.COMPLETED_WITH_PR
    assert any(cycle.acted and cycle.before and cycle.before.now for cycle in log)


def test_tasks_backing_off_and_a_run_past_its_deadline(shop: Shop, probe: ShopProbe) -> None:
    run = shop.submit("stuck", fast_deadline)
    shop.script = altered(api=(CRASH,) * 8, cli=(CRASH,) * 8)
    agree(probe.run(40, interval=DAY))
    assert shop.state(run) in (RunState.FAILED, RunState.INCOMPLETE)
    assert {"rest", "work"} <= probe.reasons()


def test_a_task_that_crashes_once_is_carried_again_when_its_backoff_ends(
    shop: Shop, probe: ShopProbe
) -> None:
    run = shop.submit("slow", patient)
    shop.script = altered(api=(CRASH, *GOOD.tasks["api"]))
    agree(probe.run(10))
    assert "rest" in probe.reasons()
    assert shop.state(run) is not RunState.QUEUED


def test_a_run_whose_step_raises_waits_for_its_backoff(shop: Shop, probe: ShopProbe) -> None:
    submit_held_out(shop.repo, shop.records)
    agree(probe.run(8, scripted=False))
    assert "backoff" in probe.reasons()


def test_a_long_interval_does_not_sleep_through_a_backoff(shop: Shop, probe: ShopProbe) -> None:
    submit_held_out(shop.repo, shop.records)
    agree(probe.run(4, scripted=False, interval=DAY))


def test_a_rate_limited_publish_waits_for_the_retry_time(shop: Shop, probe: ShopProbe) -> None:
    run = shop.submit("limited")
    shop.github.deny.append(Reply(403, "API rate limit exceeded", {"Retry-After": "900"}))
    log = probe.run(14, interval=3600.0)
    agree(log)
    assert "retry" in probe.reasons()
    assert shop.state(run) is RunState.COMPLETED_WITH_PR


def test_an_on_request_run_waits_for_the_owner_and_the_request_is_work(
    shop: Shop, probe: ShopProbe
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
    log = probe.run(14)
    agree(log)
    assert "owner" in probe.reasons()
    assert shop.state(run) is RunState.COMPLETED_WITH_PR


def test_a_paused_run_and_a_paused_store_wait_for_the_owner(shop: Shop, probe: ShopProbe) -> None:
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
    log = probe.run(26)
    agree(log)
    assert shop.state(other) is RunState.COMPLETED_WITH_PR
    assert shop.state(held) is RunState.COMPLETED_WITH_PR
    assert "owner" in probe.reasons()


def month_hook(shop: Shop) -> Callable[[RunRecord, datetime], Hold | None]:
    """Holds every carry but a verifying run's until the month ends while the store is paused by
    the month limit, as the month's hold does."""

    def hook(run: RunRecord, now: datetime) -> Hold | None:
        held = shop.backend.control.store_control()
        if run.state is RunState.VERIFYING or not (held.paused and held.changed_by == MONTH_ACTOR):
            return None
        return Hold("the month is spent", month_end(now))

    return hook


def test_a_store_held_for_the_month_publishes_but_starts_nothing(
    shop: Shop, probe: ShopProbe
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
    log = probe.run(14, interval=DAY, before_carry=month_hook(shop))
    agree(log)
    assert {"month", "work"} <= probe.reasons()
    assert shop.state(waiting) is RunState.COMPLETED_WITH_PR


def test_a_store_held_for_the_month_wakes_a_queued_run_at_the_months_end(
    shop: Shop, probe: ShopProbe
) -> None:
    run = shop.submit("waits", fast_deadline)
    shop.backend.control.set_store(True, MONTH_ACTOR, shop.wall())
    log = probe.run(5, interval=DAY, before_carry=month_hook(shop))
    agree(log)
    assert {after.at for cycle in log if (after := cycle.after) and not after.now} == {
        month_end(shop.wall())
    }
    assert probe.reasons() <= {"month", "held"}
    assert shop.state(run) is RunState.QUEUED


def test_a_loop_with_no_hook_carries_through_a_pause_by_the_month_actor(
    shop: Shop, probe: ShopProbe
) -> None:
    run = shop.submit("one")
    shop.backend.control.set_store(True, MONTH_ACTOR, shop.wall())
    agree(probe.run(14))
    assert shop.state(run) is RunState.COMPLETED_WITH_PR
    assert "month" not in probe.reasons()


def test_a_run_whose_record_cannot_be_read_is_work_whatever_the_rest_say(
    shop: Shop, probe: ShopProbe, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken, _ = submit_in_order(shop, "one", "two")
    shop.backend.control.set_store(True, OWNER, shop.wall())
    real = Viewer.view

    def view(self: Viewer, record: RunRecord, now: datetime, idle: datetime | None) -> Any:
        if record.run_id == broken:
            raise OSError("unreadable")
        return real(self, record, now, idle)

    monkeypatch.setattr(Viewer, "view", view)
    shop.loop()
    assert probe.log[-1].after == Due(True, None, Why.WORK)


def test_a_cycle_cut_short_by_stop_is_work_for_the_runs_it_did_not_reach(
    shop: Shop, probe: ShopProbe
) -> None:
    submit_in_order(shop, "one", "two")
    shop.backend.control.set_store(True, OWNER, shop.wall())
    shop.loop(stop=lambda: True)
    assert probe.log[-1].after == Due(True, None, Why.WORK)
