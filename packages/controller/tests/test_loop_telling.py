"""What the loop tells the owner's phone, and when: each kind once, nothing from before the cutover."""

import shutil
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from held_out_support import submit_held_out
from loop_support import Shop
from question_support import WRONG
from recording_channel import RecordingChannel
from slice_support import GOOD, OWNER, altered, scripted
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

import relay_controller.loop as loop_module
from relay_controller import detecting
from relay_controller.channels import ChannelError
from relay_controller.detecting import Found
from relay_controller.local import carry
from relay_controller.messages import Kind
from relay_controller.scripted import Step
from relay_domain.control import Wanted
from relay_domain.outbox import DeliveryState
from relay_domain.questions import STOP, AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.states import RunState, is_terminal
from relay_publish.publish import WORKSPACE_REPOSITORY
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


def test_a_run_whose_only_failure_the_owner_stopped_is_told_without_urgency(shop: Shop) -> None:
    asking(shop)
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("asks", at=shop.wall())
    shop.until(lambda: waiting(shop, run), channel=channel)
    (question,) = [q for q in shop.records.questions(run) if q.pending]
    shop.records.answer_question(question, STOP, OWNER, shop.wall())
    shop.until(lambda: shop.state(run) is RunState.INCOMPLETE, channel=channel)
    settle(shop, channel)
    (message,) = about(channel, Kind.RUN_FAILED)
    assert message.key == f"run/{run}/incomplete"
    assert message.body == f"Run {run[:8]} in slice-asks: stopped with work left undone."
    assert not message.urgent


def test_a_failure_deciding_whether_the_owner_stopped_the_run_still_sends_it_urgently(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> bool:
        raise OSError("the store is down")

    monkeypatch.setattr("relay_controller.stopped._stopped", broken)
    asking(shop)
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("asks", at=shop.wall())
    shop.until(lambda: waiting(shop, run), channel=channel)
    (question,) = [q for q in shop.records.questions(run) if q.pending]
    shop.records.answer_question(question, STOP, OWNER, shop.wall())
    shop.until(lambda: shop.state(run) is RunState.INCOMPLETE, channel=channel)
    settle(shop, channel)
    (message,) = about(channel, Kind.RUN_FAILED)
    assert message.urgent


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


def test_a_task_message_that_failed_to_send_still_goes_after_the_task_retries_on(
    shop: Shop,
) -> None:
    channel = RecordingChannel([ChannelError("down")])
    start(shop, channel)
    shop.script = altered(api=(CRASH, CRASH, CRASH, CRASH, *GOOD.tasks["api"]))
    run = shop.submit("flaky", patient, at=shop.wall())
    counts: list[int] = []
    for _ in range(4):
        shop.loop(channel=channel)
        (api,) = [t for t in shop.records.tasks(run) if t.task_id == "api"]
        counts.append(api.infrastructure_retries)
        shop.wall.jump(timedelta(hours=1))
    assert counts == [1, 2, 3, 4]
    (message,) = about(channel, Kind.TASK_INFRASTRUCTURE)
    assert message.key == f"task/{run}/api/3"
    settle(shop, channel)
    assert len(about(channel, Kind.TASK_INFRASTRUCTURE)) == 1


def test_an_automatic_run_the_loop_cannot_publish_here_is_told_as_ready(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("elsewhere", at=shop.wall())
    carry(shop.records, shop.records, shop.backend.scratch, run, scripted(), shop.wall)
    assert shop.state(run) is RunState.PUBLISHING
    shutil.rmtree(shop.backend.scratch.workspace(run) / WORKSPACE_REPOSITORY)
    shop.cycles(5, channel=channel)
    (ready,) = channel.sent
    assert (ready.kind, ready.key) == (
        Kind.READY_TO_PUBLISH,
        f"publishing/{run}/{shop.records.run(run).version}",
    )
    assert shop.pulls() == []


def test_a_skipped_message_is_said_once_for_the_process(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    def skipped(*args: Any) -> Found:
        found = Found()
        found.skipped = 1
        return found

    monkeypatch.setattr(detecting, "ended", skipped)
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("one", at=shop.wall())
    shop.until(lambda: shop.state(run) is RunState.COMPLETED_WITH_PR)
    said: list[str] = []
    shop.cycles(6, channel=channel, say=said.append)
    assert len([line for line in said if "not an id" in line]) == 1
    assert not any(run in line for line in said)


class Silent:
    """Takes the place of `Telling` and does nothing, as it did before notifications."""

    def __init__(self, *args: Any) -> None:
        pass

    def begin(self) -> None:
        pass

    def listed(self, *args: Any) -> None:
        pass

    def visited(self, *args: Any) -> None:
        pass

    def send(self) -> None:
        pass


class Reads:
    """Counts every call the loop makes on the run records."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.calls: Counter[str] = Counter()

    def __getattr__(self, name: str) -> Any:
        self.calls[name] += 1
        return getattr(self.real, name)


def test_with_no_channel_the_loop_reads_no_more_records_than_without_telling(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    asking(shop)
    run = shop.submit("asks")
    shop.until(lambda: waiting(shop, run))
    reads = Reads(shop.backend.records)
    object.__setattr__(shop.backend, "records", reads)
    monkeypatch.setattr(loop_module, "Telling", Silent)
    shop.cycles(5)
    without = reads.calls.copy()
    reads.calls.clear()
    monkeypatch.undo()
    shop.cycles(5)
    assert sum(without.values()) > 0
    assert reads.calls == without


def with_wait(hours: int | None) -> Callable[[dict[str, Any]], None]:
    def edit(run: dict[str, Any]) -> None:
        patient(run)
        run["execution"]["max_semantic_attempts_per_task"] = 1
        if hours is not None:
            run["schema_version"] = "1.3"
            run["execution"]["answer_default_hours"] = hours

    return edit


def asking_by_default(shop: Shop, *after: Step) -> None:
    ask = Step(
        status=ResultStatus.BLOCKED,
        summary="they disagree",
        questions=(
            AskedQuestion(
                kind=QuestionKind.CONFLICT,
                text="Which wins?",
                choices=("The check", "The brief"),
                default_choice="The brief",
            ),
        ),
    )
    shop.script = altered(api=(ask, *(after or GOOD.tasks["api"])))


def test_a_default_that_was_taken_is_told_once_however_often_the_run_is_scanned(
    shop: Shop,
) -> None:
    asking_by_default(shop)
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("defaults", with_wait(8), at=shop.wall())
    shop.until(lambda: waiting(shop, run), channel=channel)
    assert about(channel, Kind.QUESTION_DEFAULTED) == []
    shop.wall.jump(timedelta(hours=9))
    shop.until(lambda: not waiting(shop, run), channel=channel)
    settle(shop, channel)
    (told,) = about(channel, Kind.QUESTION_DEFAULTED)
    assert told.key == f"defaulted/{run}/api-1-1"
    assert "choice 2 was taken" in told.body


def test_a_default_taken_in_the_carry_that_ends_the_run_is_still_told(shop: Shop) -> None:
    asking_by_default(shop, WRONG, WRONG)
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("ending", with_wait(8), at=shop.wall())
    shop.until(lambda: waiting(shop, run), channel=channel)
    shop.wall.jump(timedelta(hours=9))
    shop.until(lambda: is_terminal(shop.state(run)), channel=channel)
    settle(shop, channel)
    assert len(about(channel, Kind.QUESTION_DEFAULTED)) == 1


def test_with_no_wait_set_no_default_is_told(shop: Shop) -> None:
    asking_by_default(shop)
    channel = RecordingChannel()
    start(shop, channel)
    run = shop.submit("no wait", with_wait(None), at=shop.wall())
    shop.until(lambda: waiting(shop, run), channel=channel)
    shop.wall.jump(timedelta(hours=100))
    shop.loop(channel=channel)
    settle(shop, channel)
    assert waiting(shop, run)
    assert about(channel, Kind.QUESTION_DEFAULTED) == []
