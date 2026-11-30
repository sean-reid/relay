"""The sender over a real file outbox: how many go out, in what order, and what a failure does."""

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from loop_support import Heard
from recording_channel import RecordingChannel

from relay_controller.channels import ChannelError
from relay_controller.messages import Ident, Kind, Message, compose, run_key
from relay_controller.sending import REFUSED_REASON, Sender
from relay_domain.outbox import DeliveryState, Sent
from relay_domain.states import RunState
from relay_store.backend import Backend, file_backend
from relay_store.budget import clip
from relay_store.errors import StoreUnavailableError

START = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def step(self, by: timedelta) -> None:
        self.now += by


def message(number: int, urgent: bool = False, age: int = 0) -> Message:
    state = RunState.FAILED if urgent else RunState.MERGED
    kind = Kind.RUN_FAILED if urgent else Kind.RUN_FINISHED
    run = Ident(f"run-{number}")
    return compose(
        kind,
        run_key(run, state),
        project=Ident("demo"),
        run_id=run,
        state=state,
        at=START + timedelta(seconds=number - age),
    )


class Rig:
    def __init__(self, tmp_path: Path, channel: RecordingChannel | None = None) -> None:
        self.backend: Backend = file_backend(tmp_path / "store")
        self.channel = channel or RecordingChannel()
        self.clock = Clock()
        self.heard = Heard()
        self.said: list[str] = []
        self.sender = Sender(
            self.backend.outbox, self.channel, self.heard, self.clock, self.said.append
        )

    def numbers(self) -> list[str]:
        return [message.key.split("/")[1] for message in self.channel.sent]


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_two_go_out_a_cycle_urgent_first_and_then_oldest(rig: Rig) -> None:
    due = [message(3), message(1), message(2), message(5, urgent=True), message(4, urgent=True)]
    rig.sender.send(due)
    assert rig.numbers() == ["run-4", "run-5"]
    rig.sender.send(due)
    assert rig.numbers() == ["run-4", "run-5", "run-1", "run-2"]
    rig.sender.send(due)
    rig.sender.send(due)
    assert rig.numbers() == ["run-4", "run-5", "run-1", "run-2", "run-3"]
    for sent in rig.channel.sent:
        delivery = rig.backend.outbox.get(sent.key)
        assert delivery is not None
        assert delivery.state is DeliveryState.SENT


def test_six_in_ten_minutes_and_thirty_in_a_day_are_the_most_that_go_out(rig: Rig) -> None:
    due = [message(number) for number in range(45)]
    for _ in range(4):
        rig.sender.send(due)
    assert len(rig.channel.sent) == 6
    rig.clock.step(timedelta(minutes=10, seconds=1))
    rig.sender.send(due)
    assert len(rig.channel.sent) == 8

    for _ in range(80):
        rig.clock.step(timedelta(minutes=10, seconds=1))
        rig.sender.send(due)
    assert len(rig.channel.sent) == 30
    assert len(set(rig.numbers())) == 30

    rig.clock.now = START + timedelta(hours=25)
    rig.sender.send(due)
    assert len(rig.channel.sent) == 32


def test_an_urgent_message_goes_past_the_cap_up_to_twice_it(rig: Rig) -> None:
    due = [message(number, urgent=True) for number in range(20)]
    for _ in range(10):
        rig.sender.send(due)
        rig.clock.step(timedelta(seconds=1))
    assert len(rig.channel.sent) == 12
    rig.clock.step(timedelta(minutes=10))
    rig.sender.send(due)
    assert len(rig.channel.sent) == 14


def test_a_message_over_the_cap_waits_and_urgent_ones_behind_it_still_go(rig: Rig) -> None:
    quiet = [message(number) for number in range(6)]
    for _ in range(3):
        rig.sender.send(quiet)
    urgent = message(9, urgent=True)
    rig.sender.send([*quiet, message(7), urgent])
    assert rig.numbers()[-1] == "run-9"
    assert "run-7" not in rig.numbers()


def test_a_failure_that_may_pass_is_recorded_by_its_word(tmp_path: Path) -> None:
    rig = Rig(tmp_path, RecordingChannel([ChannelError("down")]))
    one = message(1)
    rig.sender.send([one])
    delivery = rig.backend.outbox.get(one.key)
    assert delivery is not None
    assert (delivery.state, delivery.error, delivery.tries) == (
        DeliveryState.FAILED,
        "ChannelError",
        1,
    )
    assert rig.heard.notices == []


def test_a_retry_waits_for_the_backoff_and_a_success_resets_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, RecordingChannel([ChannelError("down"), ChannelError("down")]))
    one, two = message(1), message(2)
    rig.sender.send([one, two])
    rig.clock.step(timedelta(seconds=59))
    rig.sender.send([one, two])
    assert rig.channel.failures != []
    assert rig.channel.sent == []
    rig.clock.step(timedelta(seconds=2))
    rig.sender.send([one, two])
    assert rig.channel.failures == []
    assert rig.channel.sent == []
    rig.clock.step(timedelta(seconds=119))
    rig.sender.send([one, two])
    assert rig.channel.sent == []
    rig.clock.step(timedelta(seconds=2))
    rig.sender.send([one, two])
    assert rig.numbers() == ["run-1", "run-2"]
    delivery = rig.backend.outbox.get(one.key)
    assert delivery is not None
    assert (delivery.state, delivery.tries) == (DeliveryState.SENT, 3)

    rig.channel.failures.append(ChannelError("down"))
    rig.sender.send([message(3)])
    rig.clock.step(timedelta(seconds=61))
    rig.sender.send([message(3)])
    assert rig.numbers()[-1] == "run-3"


def test_retry_after_is_honoured_over_the_default(tmp_path: Path) -> None:
    rig = Rig(tmp_path, RecordingChannel([ChannelError("slow", retry_after=300)]))
    one = message(1)
    rig.sender.send([one])
    rig.clock.step(timedelta(seconds=299))
    rig.sender.send([one])
    assert rig.channel.sent == []
    rig.clock.step(timedelta(seconds=2))
    rig.sender.send([one])
    assert rig.numbers() == ["run-1"]


class Outcomes:
    """A channel that answers each send from a list: None accepts, an error is raised."""

    def __init__(self, *outcomes: ChannelError | None) -> None:
        self.outcomes = list(outcomes)
        self.sent: list[Message] = []
        self.tried: list[Message] = []

    def send(self, message: Message) -> None:
        self.tried.append(message)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome
        self.sent.append(message)


def refused() -> ChannelError:
    return ChannelError("no", permanent=True)


def with_channel(rig: Rig, channel: Outcomes) -> None:
    rig.sender = Sender(rig.backend.outbox, channel, rig.heard, rig.clock, rig.said.append)


def test_one_refused_message_is_closed_and_sending_goes_on(tmp_path: Path) -> None:
    rig, channel = Rig(tmp_path), Outcomes(None, refused(), None)
    with_channel(rig, channel)
    due = [message(1), message(2), message(3)]
    rig.sender.send(due)
    rig.sender.send(due)
    assert [m.key.split("/")[1] for m in channel.sent] == ["run-1", "run-3"]
    delivery = rig.backend.outbox.get(message(2).key)
    assert delivery is not None
    assert (delivery.state, delivery.error) == (DeliveryState.FAILED, "ChannelRefused")
    assert rig.heard.notices == []
    rig.clock.step(timedelta(hours=3))
    rig.sender.send(due)
    assert len(channel.tried) == 3

    again = Rig(tmp_path)
    with_channel(again, Outcomes())
    again.sender.send([message(2)])
    assert again.sender.__dict__["_channel"].tried == []


def test_three_refusals_in_a_row_stop_sending_for_the_process_with_one_notice(
    tmp_path: Path,
) -> None:
    rig, channel = Rig(tmp_path), Outcomes(refused(), refused(), refused())
    with_channel(rig, channel)
    due = [message(number) for number in range(1, 6)]
    for _ in range(6):
        rig.sender.send(due)
        rig.clock.step(timedelta(hours=1))
    assert channel.sent == []
    assert len(channel.tried) == 3
    (notice,) = rig.heard.notices
    assert (notice.run_id, notice.reason) == ("", REFUSED_REASON)
    assert len([line for line in rig.said if "refused" in line]) == 1
    errors = [rig.backend.outbox.get(m.key) for m in due]
    assert [d.error if d else None for d in errors] == ["ChannelRefused"] * 3 + [None] * 2


def test_an_accepted_message_between_refusals_starts_the_count_again(tmp_path: Path) -> None:
    rig, channel = Rig(tmp_path), Outcomes(refused(), refused(), None, refused(), refused(), None)
    with_channel(rig, channel)
    due = [message(number) for number in range(1, 7)]
    for _ in range(5):
        rig.sender.send(due)
    assert len(channel.sent) == 2
    assert rig.heard.notices == []


class FlakyRecord:
    """An outbox whose `record` raises for its first `fails` calls with a Sent outcome."""

    def __init__(self, real: Any, fails: int) -> None:
        self.real, self.fails = real, fails

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)

    def record(self, key: str, kind: str, outcome: Any, at: datetime) -> Any:
        if isinstance(outcome, Sent) and self.fails:
            self.fails -= 1
            raise StoreUnavailableError("busy")
        return self.real.record(key, kind, outcome, at)


def test_a_send_whose_record_failed_is_recorded_again_before_anything_else(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    real = rig.backend.outbox
    flaky = FlakyRecord(real, 1)
    rig.sender = Sender(flaky, rig.channel, rig.heard, rig.clock, rig.said.append)
    one = message(1)
    rig.sender.send([one])
    assert real.get(one.key) is None
    assert any("could not be recorded" in line for line in rig.said)
    assert not any("busy" in line for line in rig.said)

    rig.sender.send([])
    delivery = real.get(one.key)
    assert delivery is not None
    assert delivery.state is DeliveryState.SENT
    rig.sender.send([one])
    assert len(rig.channel.sent) == 1


class SlowOutbox:
    """An outbox whose `known` takes four seconds of the injected clock and shows its budget."""

    def __init__(self, real: Any, clock: Clock) -> None:
        self.real, self.clock = real, clock
        self.left: list[float] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)

    def known(self, keys: Any) -> Any:
        self.left.append(clip(float("inf")) - time.monotonic())
        self.clock.step(timedelta(seconds=4))
        return self.real.known(keys)


def test_the_outbox_calls_of_a_cycle_share_three_seconds_and_a_spent_budget_ends_the_step(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    slow = SlowOutbox(rig.backend.outbox, rig.clock)
    rig.sender = Sender(slow, rig.channel, rig.heard, rig.clock, rig.said.append)
    rig.sender.send([message(1)])
    assert 0 < slow.left[0] <= 3
    assert len(rig.channel.sent) == 1
    assert any("could not be recorded" in line for line in rig.said)
    assert rig.backend.outbox.get(message(1).key) is None

    rig.sender.send([])
    delivery = rig.backend.outbox.get(message(1).key)
    assert delivery is not None
    assert delivery.state is DeliveryState.SENT


def test_a_send_that_runs_past_its_deadline_ends_the_cycle(tmp_path: Path) -> None:
    class Slow(RecordingChannel):
        def __init__(self, clock: Clock) -> None:
            super().__init__()
            self.clock = clock

        def send(self, message: Message) -> None:
            super().send(message)
            self.clock.step(timedelta(seconds=6))

    rig = Rig(tmp_path)
    rig.sender = Sender(rig.backend.outbox, Slow(rig.clock), rig.heard, rig.clock, rig.said.append)
    rig.sender.send([message(1), message(2)])
    delivery_one = rig.backend.outbox.get(message(1).key)
    delivery_two = rig.backend.outbox.get(message(2).key)
    assert delivery_one is not None
    assert delivery_two is None


def test_a_channel_that_raises_something_else_is_recorded_by_type_and_backed_off(
    tmp_path: Path,
) -> None:
    class Boom:
        calls = 0

        def send(self, message: Message) -> None:
            self.calls += 1
            raise RuntimeError("sk-live-secret in the reply")

    rig = Rig(tmp_path)
    boom = Boom()
    rig.sender = Sender(rig.backend.outbox, boom, rig.heard, rig.clock, rig.said.append)
    one = message(1)
    rig.sender.send([one])
    rig.sender.send([one])
    assert boom.calls == 1
    delivery = rig.backend.outbox.get(one.key)
    assert delivery is not None
    assert delivery.error == "RuntimeError"
    assert not any("sk-live" in line for line in rig.said)


def test_a_delivery_given_up_or_sent_is_never_sent_again(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    one = message(1)
    rig.backend.outbox.record(one.key, one.kind.value, Sent(), START)
    rig.sender.send([one])
    assert rig.channel.sent == []
