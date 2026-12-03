"""The loop's idle exit: when it decides, what it leaves, and what keeps it from deciding."""

import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from due_support import fast_deadline, month_hook, on_request
from loop_support import START, Shop
from recording_channel import RecordingChannel
from slice_support import OWNER, T0

import relay_controller.loop as loop_module
from relay_controller.channels import ChannelError
from relay_controller.heartbeat import Heartbeat
from relay_controller.held import MONTH_ACTOR
from relay_controller.holds import Hold
from relay_controller.idling import (
    IDLE,
    NOT_RECORDED,
    START_COST_MARGIN,
    IdleExit,
    Idling,
    Sleeping,
)
from relay_controller.loop_listing import list_runs
from relay_controller.loop_state import LoopState
from relay_controller.parking import parked_runs, unparked_work
from relay_controller.watching import Verdict, Watcher, judge, read
from relay_domain.lifecycle import PARKED_LIMIT, Parked, Why
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.work import month_end
from relay_store.errors import StoreUnavailableError
from relay_store.work_view import StoredView, store_views

IDLE_AFTER = 600.0
HOST = "this-mac"


def elapsed(shop: Shop) -> float:
    return (shop.wall.now - START).total_seconds()


@dataclass
class Exit:
    """The idle exit's two hooks, recording the order they were called in."""

    shop: Shop
    after: float = IDLE_AFTER
    min_uptime: float = 0.0
    fail: bool = False
    order: list[str] = field(default_factory=list)
    left: list[Sleeping] = field(default_factory=list)
    beats: list[Heartbeat] = field(default_factory=list)
    said: list[str] = field(default_factory=list)

    def config(self) -> IdleExit:
        return IdleExit(self.after, self.min_uptime, 0.0, self._flush, self._record)

    def _flush(self) -> None:
        self.order.append("flush")

    def _record(self, sleeping: Sleeping, now: datetime) -> None:
        self.order.append("record")
        if self.fail:
            raise StoreUnavailableError("the table is away")
        self.left.append(sleeping)

    def loop(self, stop: Callable[[], bool] = lambda: False, **options: Any) -> int:
        return self.shop.loop(
            stop=stop,
            once=False,
            idle=self.config(),
            monotonic=lambda: elapsed(self.shop),
            say=self.said.append,
            on_beat=self.beats.append,
            **options,
        )


@pytest.fixture
def exit_(shop: Shop) -> Exit:
    return Exit(shop)


def heartbeat(shop: Shop) -> dict[str, Any]:
    found: dict[str, Any] = json.loads((shop.root / "loop" / "heartbeat.json").read_text())
    return found


def hours(run_id: str, hold: timedelta) -> Callable[[RunRecord, datetime], Hold | None]:
    return lambda run, now: Hold("quiet hours", START + hold) if run.run_id == run_id else None


def test_a_loop_with_nothing_to_do_exits_10_once_it_has_been_idle_for_the_time(
    shop: Shop, exit_: Exit
) -> None:
    assert exit_.loop() == IDLE == 10
    assert elapsed(shop) >= IDLE_AFTER
    assert elapsed(shop) < IDLE_AFTER + 60
    (left,) = exit_.left
    cutover = LoopState.open(shop.root, shop.wall(), lambda: None, lambda line: None).cutover_at
    assert left == Sleeping(None, cutover, ())
    assert exit_.order == ["flush", "record"]


def test_it_does_not_exit_before_the_minimum_uptime(shop: Shop, exit_: Exit) -> None:
    exit_.after, exit_.min_uptime = 60.0, 900.0
    assert exit_.loop() == IDLE
    assert elapsed(shop) >= 900


def test_it_does_not_exit_while_something_is_due_within_the_margin(shop: Shop, exit_: Exit) -> None:
    run_id = shop.submit("one")
    hook = hours(run_id, START_COST_MARGIN - timedelta(minutes=1))
    exit_.after = 30.0
    status = exit_.loop(stop=lambda: elapsed(shop) >= 1100, before_carry=hook)
    assert status == 0
    assert exit_.left == []
    assert shop.state(run_id) is RunState.QUEUED


def test_it_does_not_exit_while_a_notice_is_unsettled(shop: Shop, exit_: Exit) -> None:
    shop.submit("one")
    failures = [ChannelError("the service is away") for _ in range(3)]
    channel = RecordingChannel(failures)
    exit_.after = 120.0
    assert exit_.loop(channel=channel) == IDLE
    assert channel.failures == []
    assert channel.sent
    assert elapsed(shop) >= 60 + 120 + 240 + exit_.after


def test_a_step_in_any_cycle_resets_the_idle_time(shop: Shop, exit_: Exit) -> None:
    exit_.after = 300.0
    submitted: list[str] = []

    def submit_when_nearly_idle() -> bool:
        if not submitted and elapsed(shop) >= 250:
            submitted.append(shop.submit("late", at=START))
        return False

    assert exit_.loop(stop=submit_when_nearly_idle) == IDLE
    (run_id,) = submitted
    assert shop.state(run_id) is RunState.COMPLETED_WITH_PR
    assert elapsed(shop) >= 250 + exit_.after


def test_a_run_submitted_after_the_idle_check_is_worked_and_not_slept_through(
    shop: Shop, exit_: Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    submitted: list[str] = []
    real = Idling._quiet

    def quiet(self: Idling, loop: Any, cycle: Any) -> Any:
        found = real(self, loop, cycle)
        if found is not None and elapsed(shop) >= IDLE_AFTER and not submitted:
            submitted.append(shop.submit("late", at=START))
        return found

    monkeypatch.setattr(Idling, "_quiet", quiet)
    assert exit_.loop() == IDLE
    (run_id,) = submitted
    assert shop.state(run_id) is RunState.COMPLETED_WITH_PR
    assert elapsed(shop) >= IDLE_AFTER + IDLE_AFTER


def test_a_store_error_while_deciding_is_not_idle(
    shop: Shop, exit_: Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = list_runs

    def listing(backend: Any) -> Any:
        if elapsed(shop) >= IDLE_AFTER:
            raise StoreUnavailableError("the table is away")
        return real(backend)

    monkeypatch.setattr("relay_controller.loop.list_runs", listing)
    assert exit_.loop(stop=lambda: elapsed(shop) >= IDLE_AFTER + 120) == 0
    assert exit_.left == []


def test_a_due_that_raises_is_not_idle_and_is_said_once(
    shop: Shop, exit_: Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = loop_module._Loop.due

    def due(loop: Any, done: Any) -> Any:
        if elapsed(shop) >= 60:
            raise ValueError("a view cannot be read")
        return real(loop, done)

    monkeypatch.setattr(loop_module._Loop, "due", due)
    assert exit_.loop(stop=lambda: elapsed(shop) >= IDLE_AFTER + 120) == 0
    assert exit_.left == []
    assert [line for line in exit_.said if "could not be decided" in line] == [
        "loop: whether it is idle could not be decided (ValueError)"
    ]


def test_the_exit_flushes_marks_the_heartbeat_and_then_records(shop: Shop, exit_: Exit) -> None:
    seen: list[dict[str, Any]] = []
    record = exit_._record

    def watching(sleeping: Sleeping, now: datetime) -> None:
        seen.append(heartbeat(shop))
        record(sleeping, now)

    exit_._record = watching  # type: ignore[method-assign]
    assert exit_.loop() == IDLE
    assert exit_.order == ["flush", "record"]
    assert seen[0]["stopped"] is True
    assert seen[0]["idle"] is True


def test_a_sleep_that_cannot_be_recorded_exits_with_a_failure_and_not_10(
    shop: Shop, exit_: Exit
) -> None:
    exit_.fail = True
    assert exit_.loop() == NOT_RECORDED != IDLE
    assert exit_.order == ["flush", "record"]
    assert heartbeat(shop)["idle"] is True
    assert any(
        "sleep record was not written (StoreUnavailableError)" in line for line in exit_.said
    )


def test_the_watcher_reads_an_idle_stop_as_clean_and_sends_nothing(shop: Shop, exit_: Exit) -> None:
    assert exit_.loop() == IDLE
    stopped = read(shop.root)
    assert stopped is not None
    assert stopped.idle is True
    assert judge(stopped, shop.wall(), stopped.host).verdict is Verdict.STOPPED_IDLE
    channel = RecordingChannel()
    watcher = Watcher(
        shop.root,
        shop.backend.outbox,
        channel,
        clock=shop.wall,
        monotonic=lambda: 0.0,
        interval=60.0,
        say=lambda line: None,
        host=stopped.host,
        settle=False,
    )
    shop.wall.jump(timedelta(hours=3))
    assert watcher.check().verdict is Verdict.STOPPED_IDLE
    assert channel.sent == []


def test_a_run_in_a_long_backoff_is_parked_as_backoff_and_its_end_is_the_wake(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    state = LoopState.open(shop.root, START, lambda: None, lambda line: None)
    for _ in range(7):
        failed = state.step_failed(run_id, shop.wall())
    assert failed.not_before is not None
    assert exit_.loop() == IDLE
    version = shop.records.run(run_id).version
    (left,) = exit_.left
    assert left.parked == (Parked(run_id=run_id, version=version, why=Why.BACKOFF),)
    assert left.wake_at == failed.not_before


def test_a_run_under_a_hook_hold_is_parked_as_hold(shop: Shop, exit_: Exit) -> None:
    run_id = shop.submit("one")
    until = START + timedelta(hours=2)
    assert exit_.loop(before_carry=hours(run_id, timedelta(hours=2))) == IDLE
    (left,) = exit_.left
    version = shop.records.run(run_id).version
    assert left.parked == (Parked(run_id=run_id, version=version, why=Why.HOLD),)
    assert left.wake_at == until


def test_a_publish_the_loop_cannot_make_is_parked_as_workspace(shop: Shop, exit_: Exit) -> None:
    run_id = shop.submit("one", on_request)
    shop.until(lambda: shop.state(run_id) is RunState.PUBLISHING)
    run = shop.records.run(run_id)
    shop.records.request_publish(run, OWNER, shop.wall())
    shutil.rmtree(shop.backend.scratch.workspace(run_id))
    assert exit_.loop() == IDLE
    (left,) = exit_.left
    version = shop.records.run(run_id).version
    assert left.parked == (Parked(run_id=run_id, version=version, why=Why.WORKSPACE),)
    assert left.wake_at is None


def test_a_run_whose_records_cannot_be_read_keeps_the_loop_up_and_it_says_so_once(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one", on_request)
    shop.until(lambda: shop.state(run_id) is RunState.PUBLISHING)
    other = shop.submit("two", on_request, at=T0 + timedelta(seconds=5))
    (shop.backend.scratch.run_directory(other) / "run.json").write_text("{")
    status = exit_.loop(stop=lambda: elapsed(shop) >= IDLE_AFTER + 300)
    assert status == 0
    assert exit_.left == []
    assert [line for line in exit_.said if "cannot be read, so the loop does not exit idle" in line]
    assert [notice.run_id for notice in shop.heard.notices] == [other]
    assert shop.heard.notices[0].reason == loop_module.DAMAGED_REASON


def test_a_deadline_inside_a_hold_is_the_wake_and_not_the_end_of_the_hold(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one", fast_deadline)
    assert exit_.loop(before_carry=hours(run_id, timedelta(hours=5))) == IDLE
    (left,) = exit_.left
    assert left.wake_at == START + timedelta(hours=1)
    assert [each.why for each in left.parked] == [Why.HOLD]


def test_a_month_held_run_is_not_parked_and_the_wake_is_the_end_of_the_month(
    shop: Shop, exit_: Exit
) -> None:
    shop.backend.control.set_store(True, MONTH_ACTOR, START)
    shop.submit("one")
    assert exit_.loop(before_carry=month_hook(shop)) == IDLE
    (left,) = exit_.left
    assert left.parked == ()
    assert left.wake_at == month_end(START)


def test_work_the_sleep_does_not_park_is_found_after_the_sleep_is_decided(
    shop: Shop, exit_: Exit
) -> None:
    run_id = shop.submit("one")
    assert exit_.loop(before_carry=hours(run_id, timedelta(hours=2))) == IDLE
    (left,) = exit_.left
    backend, now = shop.backend, shop.wall()
    assert not unparked_work(backend, left.parked, left.cutover_at, now)
    (parked,) = left.parked
    stale = (Parked(run_id=run_id, version=parked.version + 1, why=Why.HOLD),)
    assert unparked_work(backend, stale, left.cutover_at, now)
    shop.submit("late", at=START)
    assert unparked_work(backend, left.parked, left.cutover_at, now)


def test_more_parked_runs_than_the_cap_keep_the_loop_up_and_it_says_so_once(
    shop: Shop, exit_: Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("relay_controller.parking.PARKED_LIMIT", 1)
    first, second = shop.submit("one"), shop.submit("two", at=T0 + timedelta(seconds=1))
    hook = hours(first, timedelta(hours=2))

    def both(run: RunRecord, now: datetime) -> Hold | None:
        return hook(run, now) or hours(second, timedelta(hours=2))(run, now)

    assert exit_.loop(stop=lambda: elapsed(shop) >= IDLE_AFTER + 300, before_carry=both) == 0
    assert exit_.left == []
    assert len([line for line in exit_.said if "more than 1 runs are parked" in line]) == 1


@pytest.mark.parametrize(("runs", "kept"), [(PARKED_LIMIT, True), (PARKED_LIMIT + 1, False)])
def test_the_cap_on_parked_runs_holds_at_its_real_value(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, runs: int, kept: bool
) -> None:
    """The real `parked_runs` over a store listing of `runs` live runs, each a copy of one real
    run's view; a loop of that many real runs takes about six minutes a case."""
    assert PARKED_LIMIT == 500
    backend = shop.backend
    shop.submit("one")
    real = store_views(shop.records, backend.inputs, backend.control, T0, backend.scratch)
    (one,) = real.views
    ids = [f"{number:032x}" for number in range(runs)]
    listed = tuple(StoredView(run_id, 0, one.view) for run_id in ids)
    monkeypatch.setattr(
        "relay_controller.parking.store_views", lambda *args: replace(real, views=listed)
    )
    held = {run_id: replace(one.view, carry_held_until=T0 + timedelta(hours=2)) for run_id in ids}
    loop = SimpleNamespace(
        backend=backend,
        clock=lambda: T0,
        state=SimpleNamespace(cutover_at=T0 - timedelta(days=1)),
        judged=lambda done: SimpleNamespace(views=held),
    )
    said: list[str] = []
    found = parked_runs(loop, None, lambda key, line: said.append(line))  # type: ignore[arg-type]
    if kept:
        assert found is not None
        assert len(found) == PARKED_LIMIT
        assert said == []
    else:
        assert found is None
        assert said == [
            f"loop: more than {PARKED_LIMIT} runs are parked, so the loop does not exit idle"
        ]


def test_a_listing_that_fails_only_on_the_final_decision_is_not_idle_that_time(
    shop: Shop, exit_: Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_quiet, real_list = Idling._quiet, list_runs
    armed = [False, 0]

    def quiet(self: Idling, loop: Any, cycle: Any) -> Any:
        found = real_quiet(self, loop, cycle)
        if found is not None and elapsed(shop) >= IDLE_AFTER and not armed[1]:
            armed[0] = True
        return found

    def listing(backend: Any) -> Any:
        if armed[0]:
            armed[0], armed[1] = False, 1
            raise StoreUnavailableError("the table is away")
        return real_list(backend)

    monkeypatch.setattr(Idling, "_quiet", quiet)
    monkeypatch.setattr("relay_controller.loop.list_runs", listing)
    assert exit_.loop() == IDLE
    assert armed[1] == 1
    assert elapsed(shop) >= IDLE_AFTER + IDLE_AFTER


def test_a_run_that_appears_between_the_two_reads_keeps_the_loop_up_that_time(
    shop: Shop, exit_: Exit, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = store_views
    appeared: list[str] = []

    def reading(*args: Any, **named: Any) -> Any:
        if not appeared:
            appeared.append(shop.submit("late", at=START))
        return real(*args, **named)

    monkeypatch.setattr("relay_controller.parking.store_views", reading)
    assert exit_.loop() == IDLE
    assert any("changed while the loop decided" in line for line in exit_.said)
    assert shop.state(appeared[0]) is RunState.COMPLETED_WITH_PR


class Failing:
    def __init__(self, error: ChannelError) -> None:
        self.error = error
        self.tries = 0

    def send(self, message: object) -> None:
        self.tries += 1
        raise self.error


def test_a_notice_the_topic_refuses_for_good_does_not_keep_the_loop_up(
    shop: Shop, exit_: Exit
) -> None:
    shop.submit("one")
    channel = Failing(ChannelError("denied", permanent=True, code="InvalidParameter"))
    assert exit_.loop(channel=channel) == IDLE
    assert channel.tries == 1
    assert elapsed(shop) < 60 + exit_.after + 60
    assert any("InvalidParameter" in line for line in exit_.said)


def test_a_notice_that_keeps_failing_holds_the_loop_up_for_half_an_hour_and_no_longer(
    shop: Shop, exit_: Exit
) -> None:
    shop.submit("one")
    channel = Failing(ChannelError("the service is away"))
    exit_.after = 120.0
    assert exit_.loop(channel=channel) == IDLE
    assert 30 * 60 <= elapsed(shop) < 30 * 60 + exit_.after + 120
    assert channel.tries < 20
