"""The loop's hook that lets its caller hold a run back from the next carry."""

import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from loop_support import START, Shop

import relay_controller.loop as loop_module
from bundle_fixture import seam
from relay_controller.held import MONTH_ACTOR, NOT_HELD
from relay_controller.holds import Hold
from relay_controller.local import _Session, carry
from relay_controller.stopping import stop_due
from relay_domain.questions import Asker, Question, QuestionKind
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState

HOUR = timedelta(hours=1)
FAR = timedelta(days=30)


def watch_carry(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = carry

    def spy(records: Any, inputs: Any, scratch: Any, run_id: str, *rest: Any, **named: Any) -> Any:
        calls.append(run_id)
        return real(records, inputs, scratch, run_id, *rest, **named)

    monkeypatch.setattr(loop_module, "carry", spy)
    return calls


def holding(*run_ids: str, until: datetime, reason: str = "quiet hours") -> Any:
    def hook(run: RunRecord, now: datetime) -> Hold | None:
        return Hold(reason, until) if run.run_id in run_ids else None

    return hook


def heartbeat(shop: Shop) -> dict[str, Any]:
    beat: dict[str, Any] = json.loads((shop.root / "loop" / "heartbeat.json").read_text())
    return beat


def slow(run: dict[str, Any]) -> None:
    run["execution"].update(deadline_hours=2, max_infrastructure_retries=2)


def test_a_hold_skips_the_carry_sleeps_until_it_ends_and_is_named_in_the_heartbeat(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = shop.submit("one")
    calls = watch_carry(monkeypatch)
    hook = holding(run_id, until=START + timedelta(minutes=10))
    shop.loop(stop=lambda: bool(shop.wall.slept), once=False, interval=3600, before_carry=hook)
    assert calls == []
    assert shop.wall.slept == [600.0]
    assert shop.state(run_id) is RunState.QUEUED
    assert heartbeat(shop)["last"] == f"held {run_id}: quiet hours"


def test_a_held_run_waits_while_the_other_is_worked(shop: Shop) -> None:
    held, other = shop.submit("one"), shop.submit("two")
    hook = holding(held, until=START + FAR)
    shop.until(lambda: shop.state(other) is RunState.COMPLETED_WITH_PR, before_carry=hook)
    assert shop.state(held) is RunState.QUEUED
    assert not shop.records.tasks(held)


def test_a_run_goes_on_once_its_hold_ends(shop: Shop) -> None:
    run_id = shop.submit("one")
    hook = holding(run_id, until=START + HOUR)
    shop.loop(before_carry=hook)
    assert shop.state(run_id) is RunState.QUEUED
    shop.wall.jump(HOUR)
    shop.until(lambda: shop.state(run_id) is RunState.COMPLETED_WITH_PR, before_carry=hook)


def test_a_hook_that_raises_backs_that_run_off_and_the_loop_goes_on(shop: Shop) -> None:
    broken, other = shop.submit("one"), shop.submit("two")

    def hook(run: RunRecord, now: datetime) -> Hold | None:
        if run.run_id == broken:
            raise ValueError("the schedule could not be read")
        return None

    assert shop.loop(before_carry=hook) == 0
    shop.until(lambda: shop.state(other) is RunState.COMPLETED_WITH_PR, before_carry=hook)
    (notice,) = shop.heard.notices
    assert notice.run_id == broken
    assert shop.state(broken) is RunState.QUEUED


def test_an_expired_run_is_carried_and_stopped_whatever_the_hook_says(shop: Shop) -> None:
    run_id = shop.submit("one", slow)
    hook = holding(run_id, until=START + FAR)
    shop.loop(before_carry=hook)
    assert shop.state(run_id) is RunState.QUEUED
    shop.wall.jump(timedelta(hours=3))
    shop.loop(before_carry=hook)
    assert shop.state(run_id) is RunState.FAILED


def test_a_hold_never_sleeps_past_the_deadline(shop: Shop) -> None:
    run_id = shop.submit("one", slow)
    hook = holding(run_id, until=START + FAR)
    shop.loop(
        stop=lambda: bool(shop.wall.slept),
        once=False,
        interval=FAR.total_seconds(),
        before_carry=hook,
    )
    assert shop.wall.slept == [3600.0]


def test_a_hold_during_a_month_pause_sleeps_to_its_end_and_not_to_a_deadline_that_moves(
    shop: Shop,
) -> None:
    run_id = shop.submit("one", slow)
    shop.backend.control.set_store(True, MONTH_ACTOR, START)
    hook = holding(run_id, until=START + FAR)
    shop.loop(
        stop=lambda: bool(shop.wall.slept),
        once=False,
        interval=FAR.total_seconds(),
        before_carry=hook,
    )
    assert shop.wall.slept == [FAR.total_seconds()]


def test_a_hold_that_has_already_ended_does_not_hold(shop: Shop) -> None:
    run_id = shop.submit("one")
    shop.until(
        lambda: shop.state(run_id) is RunState.COMPLETED_WITH_PR,
        before_carry=holding(run_id, until=START),
    )


def ask(shop: Shop, run_id: str, at: datetime) -> None:
    shop.records.ask(
        [
            Question(
                schema_version="1.0",
                question_id="api-1-1",
                run_id=run_id,
                task_id="api",
                attempt_id="api-1",
                kind=QuestionKind.OTHER,
                text="Which wins?",
                asked_by=Asker.CONTROLLER,
                asked_at=at,
            )
        ]
    )


def test_a_hold_sleeps_to_the_deadline_while_a_question_is_pending(shop: Shop) -> None:
    run_id = shop.submit("one", slow)
    ask(shop, run_id, START)
    hook = holding(run_id, until=START + FAR)
    shop.loop(
        stop=lambda: bool(shop.wall.slept),
        once=False,
        interval=FAR.total_seconds(),
        before_carry=hook,
    )
    assert shop.wall.slept == [3600.0]


def test_a_deadline_already_behind_a_pending_question_does_not_make_the_loop_spin(
    shop: Shop,
) -> None:
    run_id = shop.submit("one", slow)
    shop.wall.jump(timedelta(hours=3))
    ask(shop, run_id, START + timedelta(hours=2))
    hook = holding(run_id, until=START + timedelta(hours=3, minutes=40))
    shop.loop(stop=lambda: bool(shop.wall.slept), once=False, interval=3600, before_carry=hook)
    assert shop.wall.slept == [2400.0]
    assert shop.state(run_id) is RunState.QUEUED


def test_a_hold_with_a_naive_time_fails_that_runs_step_and_the_loop_goes_on(shop: Shop) -> None:
    broken, other = shop.submit("one"), shop.submit("two")

    def hook(run: RunRecord, now: datetime) -> Hold | None:
        return Hold("naive", datetime(2030, 1, 1)) if run.run_id == broken else None

    assert shop.loop(before_carry=hook) == 0
    shop.until(lambda: shop.state(other) is RunState.COMPLETED_WITH_PR, before_carry=hook)
    assert [notice.run_id for notice in shop.heard.notices] == [broken]
    assert shop.state(broken) is RunState.QUEUED


def test_a_stop_that_was_interrupted_is_finished_whatever_the_hook_says(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = shop.submit("one", slow)
    shop.wall.jump(timedelta(hours=3))
    real = _Session._conclude

    def interrupted(self: _Session) -> RunRecord:
        raise KeyboardInterrupt

    monkeypatch.setattr(_Session, "_conclude", interrupted)
    with pytest.raises(KeyboardInterrupt):
        carry(*seam(shop.records), run_id, shop.worker, shop.wall, scripted=True, enduring=True)
    monkeypatch.setattr(_Session, "_conclude", real)
    run = shop.records.run(run_id)
    tasks = shop.records.tasks(run_id)
    assert run.state is RunState.RUNNING
    assert any(task.state is TaskState.CANCELLED for task in tasks)
    before_deadline = run.submitted_at
    assert stop_due(run, 2, tasks, (), before_deadline, NOT_HELD)
    shop.loop(before_carry=holding(run_id, until=START + FAR))
    assert shop.state(run_id) is RunState.FAILED
