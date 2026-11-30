"""What the loop tells the owner's phone, and when: each kind once, nothing from before the cutover."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from held_out_support import submit_held_out
from loop_support import Shop
from recording_channel import RecordingChannel
from slice_support import GOOD, OWNER, altered
from telling_support import (
    CRASH,
    about,
    asking,
    end_by_deadline,
    fast_deadline,
    finish_without_telling,
    keys,
    kinds,
    on_request,
    patient,
    start,
    state_file,
    waiting,
)

from relay_controller.messages import Kind
from relay_domain.control import Wanted
from relay_domain.outbox import DeliveryState
from relay_domain.states import RunState
from relay_store.local import RUN_RECORD_FILE


def publishing(shop: Shop, run_id: str) -> bool:
    return shop.state(run_id) is RunState.PUBLISHING


def settle(shop: Shop, channel: RecordingChannel, cycles: int = 20) -> None:
    """Twenty more cycles in one process, then a restart of the loop, on the same store."""
    shop.cycles(cycles, channel=channel)
    shop.loop(channel=channel)


def test_a_question_is_told_once_with_its_key_link_and_urgency(shop: Shop) -> None:
    asking(shop)
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("asks", at=shop.wall())
    shop.until(lambda: waiting(shop, run), channel=channel)
    (message,) = channel.sent
    (question,) = [q for q in shop.records.questions(run) if q.pending]
    assert message.kind is Kind.QUESTION
    assert message.key == f"question/{run}/{question.attempt_id}"
    assert message.link == f"/questions#question-{run}-{question.question_id}"
    assert message.urgent
    assert message.body == f"1 question waits on run {run[:8]} in slice-asks."
    delivery = shop.backend.outbox.get(message.key)
    assert delivery is not None
    assert delivery.state is DeliveryState.SENT

    settle(shop, channel)
    assert len(channel.sent) == 1

    shop.records.answer_question(question, "The check", OWNER, shop.wall())
    settle(shop, channel)
    assert len(about(channel, Kind.QUESTION)) == 1


def test_a_run_ready_to_publish_and_then_finished_is_told_each_once(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("manual", on_request, at=shop.wall())
    shop.until(lambda: publishing(shop, run), channel=channel)
    settle(shop, channel)
    (ready,) = channel.sent
    version = shop.records.run(run).version
    assert (ready.kind, ready.key, ready.link) == (
        Kind.READY_TO_PUBLISH,
        f"publishing/{run}/{version}",
        f"/runs/{run}",
    )
    assert not ready.urgent

    shop.records.request_publish(shop.records.run(run), OWNER, shop.wall())
    shop.until(lambda: shop.state(run) is RunState.COMPLETED_WITH_PR, channel=channel)
    settle(shop, channel)
    assert kinds(channel) == [Kind.READY_TO_PUBLISH, Kind.RUN_FINISHED]
    assert keys(channel)[1] == f"run/{run}/completed-with-pr"
    assert not channel.sent[1].urgent


def test_a_run_the_loop_publishes_is_told_only_when_it_finishes(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("automatic", at=shop.wall())
    shop.until(lambda: shop.state(run) is RunState.COMPLETED_WITH_PR, channel=channel)
    settle(shop, channel)
    assert keys(channel) == [f"run/{run}/completed-with-pr"]


def test_a_run_that_ends_incomplete_is_told_urgently_once(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("late", fast_deadline, at=shop.wall())
    shop.loop(channel=channel)
    shop.wall.jump(timedelta(hours=14))
    shop.loop(channel=channel)
    assert shop.state(run) is RunState.INCOMPLETE
    settle(shop, channel)
    (message,) = channel.sent
    assert (message.kind, message.key, message.urgent) == (
        Kind.RUN_FAILED,
        f"run/{run}/incomplete",
        True,
    )


def stuck_state(shop: Shop, run_id: str) -> Callable[[], bool]:
    return lambda: bool(state_file(shop)["runs"].get(run_id, {}).get("publish", {}).get("stuck"))


def test_a_publish_that_cannot_go_on_is_told_once_by_when_it_was_asked(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    shop.github.installed.clear()
    run = shop.submit("stuck", at=shop.wall())
    shop.until(stuck_state(shop, run), channel=channel)
    request = shop.records.publish_request(run)
    assert request is not None
    settle(shop, channel)
    shop.wall.jump(timedelta(hours=3))
    settle(shop, channel)
    (message,) = channel.sent
    assert message.kind is Kind.PUBLISH_STUCK
    assert message.key == f"publish/{run}/{int(request.requested_at.timestamp())}"
    assert (message.link, message.urgent) == (f"/runs/{run}", True)


def test_a_task_that_keeps_failing_for_the_infrastructure_is_told_at_its_threshold(
    shop: Shop,
) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    shop.script = altered(api=(CRASH, CRASH, CRASH, CRASH, *GOOD.tasks["api"]))
    run = shop.submit("flaky", patient, at=shop.wall())
    for _ in range(8):
        shop.loop(channel=channel)
        shop.wall.jump(timedelta(hours=1))
    settle(shop, channel)
    assert kinds(channel) == [Kind.TASK_INFRASTRUCTURE, Kind.RUN_FINISHED]
    (message,) = about(channel, Kind.TASK_INFRASTRUCTURE)
    assert message.key == f"task/{run}/api/3"
    assert (
        message.body
        == f"Task api of run {run[:8]} in slice-flaky failed 3 times for reasons outside the task."
    )
    assert not message.urgent


def test_a_run_whose_steps_keep_failing_is_told_at_one_two_four_and_eight(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    broken = submit_held_out(shop.repo, shop.records, at=shop.wall())
    for _ in range(3):
        shop.loop(scripted=False, channel=channel)
    for _ in range(2, 9):
        shop.wall.jump(timedelta(hours=1))
        shop.loop(scripted=False, channel=channel)
    assert keys(channel) == [f"step/{broken}/{count}" for count in (1, 2, 4, 8)]
    assert {message.kind for message in channel.sent} == {Kind.LOOP_TROUBLE}
    assert not any(message.urgent for message in channel.sent)


def test_a_run_whose_record_is_damaged_is_told_once(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("damaged", at=shop.wall())
    shop.loop(channel=channel)
    (shop.root / "runs" / run / RUN_RECORD_FILE).write_text("{")
    settle(shop, channel)
    (message,) = channel.sent
    assert (message.kind, message.key) == (Kind.LOOP_TROUBLE, f"damaged/{run}")


def test_nothing_from_before_the_first_start_with_a_channel_is_told(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished = shop.submit("finished")
    finish_without_telling(shop, finished)
    late = shop.submit("late", fast_deadline, at=shop.wall())
    end_by_deadline(shop, late)
    monkeypatch.delenv("RELAY_GITHUB_APP_ID")
    stuck = shop.submit("stuck", at=shop.wall())
    shop.until(stuck_state(shop, stuck))
    asking(shop)
    asks = shop.submit("asks", at=shop.wall())
    shop.until(lambda: waiting(shop, asks))
    assert shop.backend.outbox.cutover() is None

    shop.wall.jump(timedelta(hours=1))
    channel = RecordingChannel()
    shop.cycles(10, channel=channel)
    assert channel.sent == []
    cutover = shop.backend.outbox.cutover()
    assert cutover is not None

    shop.wall.jump(timedelta(hours=1))
    shop.loop(channel=channel)
    assert shop.backend.outbox.cutover() == cutover
    assert channel.sent == []

    fresh = shop.submit("fresh", at=shop.wall())
    shop.until(lambda: waiting(shop, fresh), channel=channel)
    assert kinds(channel) == [Kind.QUESTION]
    assert channel.sent[0].key.startswith(f"question/{fresh}/")


class Counting:
    """Stands in for a run's outbox and counts every call that reaches the real one."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.calls.append(name)
        return getattr(self.real, name)


def test_with_no_channel_the_outbox_is_never_touched(shop: Shop) -> None:
    asking(shop)
    counting = Counting(shop.backend.outbox)
    object.__setattr__(shop.backend, "outbox", counting)
    asks = shop.submit("one")
    shop.until(lambda: waiting(shop, asks))
    shop.script = GOOD
    manual = shop.submit("two", on_request)
    shop.until(lambda: publishing(shop, manual))
    shop.cycles(5)
    assert counting.calls == []
    shop.loop(channel=RecordingChannel())
    assert "set_cutover" in counting.calls


def test_a_paused_run_a_cancelled_run_and_a_paused_store_are_not_told(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    paused, cancelled, held = (shop.submit(name, at=shop.wall()) for name in ("a", "b", "c"))
    shop.backend.control.request(paused, Wanted.PAUSED, OWNER, shop.wall())
    shop.backend.control.request(cancelled, Wanted.CANCELLED, OWNER, shop.wall())
    shop.backend.control.set_store(True, OWNER, shop.wall())
    shop.cycles(10, channel=channel)
    assert channel.sent == []

    shop.backend.control.set_store(False, OWNER, shop.wall())
    shop.until(lambda: shop.state(held) is RunState.COMPLETED_WITH_PR, channel=channel)
    shop.cycles(10, channel=channel)
    assert shop.state(paused) is RunState.PAUSED
    assert shop.state(cancelled) is RunState.CANCELLED
    assert keys(channel) == [f"run/{held}/completed-with-pr"]


def test_a_question_asked_while_the_store_is_paused_is_told_when_it_resumes(shop: Shop) -> None:
    asking(shop)
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("asks", at=shop.wall())
    shop.until(lambda: waiting(shop, run))
    shop.backend.control.set_store(True, OWNER, shop.wall())
    shop.cycles(10, channel=channel)
    assert channel.sent == []
    shop.backend.control.set_store(False, OWNER, shop.wall())
    shop.loop(channel=channel)
    assert about(channel, Kind.QUESTION) != []
