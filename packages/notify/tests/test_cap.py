"""The forwarding cap against DynamoDB Local: budgets, windows, the notices, and two calls at once."""

import logging
import threading
from datetime import UTC, datetime
from typing import Any

import pytest
from botocore.exceptions import ConnectTimeoutError, ReadTimeoutError
from pushover_server import Reply, Server
from pushover_server import pushover as pushover

from notify_support import notifier, read_secrets, record
from relay_domain.pushover import UndeliveredError
from relay_notify.cap import (
    DAY,
    DAY_MARKER,
    HOUR,
    ORDINARY,
    PARTITION,
    PER_DAY,
    PER_HOUR,
    URGENT_HOUR,
    Admitted,
    Cap,
    CapBusyError,
    Dropped,
)

NOW = 1_800_000_000
SSM = tuple[Any, Any]


@pytest.fixture
def cap(dynamodb: Any, table: str) -> Cap:
    return Cap(dynamodb, table)


def admitted(cap: Cap, urgent: bool, at: int) -> bool:
    return isinstance(cap.admit(urgent, at), Admitted)


def dropped(cap: Cap, urgent: bool, at: int) -> Dropped:
    verdict = cap.admit(urgent, at)
    assert isinstance(verdict, Dropped)
    return verdict


def fill_hour(cap: Cap, at: int) -> None:
    for number in range(PER_HOUR):
        assert admitted(cap, True, at + number)


def test_a_message_is_admitted_and_counted_under_the_notify_partition(
    cap: Cap, dynamodb: Any, table: str
) -> None:
    assert cap.admit(False, NOW) == Admitted(NOW)
    (item,) = dynamodb.scan(TableName=table)["Items"]
    assert item["pk"] == {"S": PARTITION}
    assert item["ordinary"] == {"L": [{"N": str(NOW)}]}
    assert item["urgent"] == {"L": []}


def test_an_hour_takes_30_and_the_31st_waits_for_the_oldest_to_age_out(cap: Cap) -> None:
    fill_hour(cap, NOW)
    over = dropped(cap, True, NOW + 100)
    assert over.until == NOW + HOUR
    assert dropped(cap, True, NOW + HOUR - 1).until == NOW + HOUR
    assert cap.admit(True, NOW + HOUR) == Admitted(NOW + HOUR)


def test_ordinary_messages_get_ten_an_hour_so_urgent_ones_keep_twenty(cap: Cap) -> None:
    for number in range(10):
        assert admitted(cap, False, NOW + number)
    assert not admitted(cap, False, NOW + 20)
    for number in range(20):
        assert admitted(cap, True, NOW + 30 + number)
    assert not admitted(cap, True, NOW + 60)


def test_a_flood_of_ordinary_messages_never_costs_an_urgent_one_its_place(cap: Cap) -> None:
    results = [admitted(cap, False, NOW + number) for number in range(100)]
    assert results.count(True) == 10
    assert all(admitted(cap, True, NOW + 100 + number) for number in range(20))


def test_the_21st_urgent_message_is_dropped_though_ordinary_ones_went(cap: Cap) -> None:
    for number in range(10):
        assert admitted(cap, False, NOW + number)
    for number in range(20):
        assert admitted(cap, True, NOW + 20 + number)
    assert not admitted(cap, True, NOW + 50)
    assert not admitted(cap, False, NOW + 51)


def test_a_notice_is_due_until_it_is_recorded_as_sent(cap: Cap) -> None:
    fill_hour(cap, NOW)
    first = dropped(cap, True, NOW + 100).announce
    assert first is not None
    assert (first.marker, first.urgent, first.day, first.until) == (
        URGENT_HOUR,
        True,
        False,
        NOW + HOUR,
    )
    assert dropped(cap, True, NOW + 101).announce == first
    assert cap.told(first.marker, NOW + 102)
    for later in (103, 200, HOUR - 1):
        assert dropped(cap, True, NOW + later).announce is None


def test_urgent_notices_get_a_notice_only_every_three_hours(cap: Cap) -> None:
    fill_hour(cap, NOW)
    first = dropped(cap, True, NOW + 100).announce
    assert first is not None
    cap.told(first.marker, NOW + 100)
    later = NOW + HOUR + 1000
    fill_hour(cap, later)
    assert dropped(cap, True, later + 100).announce is None
    far = NOW + 3 * HOUR + 1000
    fill_hour(cap, far)
    again = dropped(cap, True, far + 100).announce
    assert again is not None
    assert again.until == far + HOUR


def test_an_ordinary_notice_then_an_urgent_one_when_urgent_messages_start_to_drop(
    cap: Cap,
) -> None:
    for number in range(10):
        assert admitted(cap, False, NOW + number)
    ordinary = dropped(cap, False, NOW + 600).announce
    assert ordinary is not None
    assert (ordinary.marker, ordinary.urgent) == (ORDINARY, False)
    assert cap.told(ordinary.marker, NOW + 600)
    assert dropped(cap, False, NOW + 601).announce is None
    for number in range(20):
        assert admitted(cap, True, NOW + 700 + number)
    urgent = dropped(cap, True, NOW + 1200).announce
    assert urgent is not None
    assert (urgent.marker, urgent.urgent) == (URGENT_HOUR, True)
    assert cap.told(urgent.marker, NOW + 1200)
    assert dropped(cap, True, NOW + 1201).announce is None


def test_a_day_takes_200_urgent_ones_and_has_one_notice_of_its_own(cap: Cap) -> None:
    for hour in range(PER_DAY // 20):
        for number in range(20):
            assert admitted(cap, True, NOW + hour * HOUR + number)
    over = NOW + 10 * HOUR + 100
    first = dropped(cap, True, over)
    assert first.until == NOW + DAY
    assert first.announce is not None
    assert (first.announce.marker, first.announce.day) == (DAY_MARKER, True)
    assert cap.told(DAY_MARKER, over)
    assert dropped(cap, True, over + 1).announce is None
    assert admitted(cap, True, NOW + DAY)


def test_a_day_notice_waits_while_an_hour_notice_went_in_the_last_hour(cap: Cap) -> None:
    for hour in range(10):
        for number in range(20):
            cap.admit(True, NOW + hour * HOUR + number)
    at = NOW + 10 * HOUR + 100
    cap.told(URGENT_HOUR, at - 60)
    assert dropped(cap, True, at).announce is None
    assert dropped(cap, True, at + HOUR).announce is not None


def test_a_day_takes_70_ordinary_ones_and_still_takes_an_urgent_one(cap: Cap) -> None:
    for hour in range(7):
        for number in range(10):
            assert admitted(cap, False, NOW + hour * HOUR + number)
    over = NOW + 7 * HOUR + 100
    assert dropped(cap, False, over).until == NOW + DAY
    assert admitted(cap, True, over + 1)


def test_a_slot_given_back_can_be_taken_again(cap: Cap) -> None:
    for number in range(10):
        cap.admit(False, NOW + number)
    assert not admitted(cap, False, NOW + 20)
    assert cap.release(False, NOW + 3)
    assert admitted(cap, False, NOW + 21)


def run_together(count: int, work: Any) -> None:
    start = threading.Barrier(count)

    def call() -> None:
        start.wait()
        work()

    threads = [threading.Thread(target=call) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def test_callers_at_once_never_take_more_than_the_hour_holds(dynamodb: Any, table: str) -> None:
    taken: list[int] = []

    def work() -> None:
        mine = Cap(dynamodb, table)
        for _ in range(10):
            try:
                if isinstance(mine.admit(True, NOW), Admitted):
                    taken.append(1)
            except CapBusyError:
                continue

    run_together(8, work)
    assert 0 < len(taken) <= PER_HOUR
    follow = Cap(dynamodb, table)
    for _ in range(PER_HOUR - len(taken)):
        assert isinstance(follow.admit(True, NOW), Admitted)
    assert isinstance(follow.admit(True, NOW), Dropped)


class Flaky:
    """A table client that raises a botocore timeout from its calls after `after` of them."""

    def __init__(self, real: Any, error: Any = ReadTimeoutError, after: int = 0) -> None:
        self.real, self.error, self.left = real, error, after

    def _check(self) -> None:
        if self.left <= 0:
            raise self.error(endpoint_url="http://127.0.0.1:1")
        self.left -= 1

    def get_item(self, **options: Any) -> Any:
        self._check()
        return self.real.get_item(**options)

    def put_item(self, **options: Any) -> Any:
        self._check()
        return self.real.put_item(**options)


def event(number: int, urgent: bool) -> dict[str, Any]:
    return {
        "Records": [
            record(
                f"Notice {number}",
                "text",
                relay_kind="notice",
                relay_urgent="true" if urgent else "false",
            )
        ]
    }


def clock_at(start: float) -> tuple[list[float], Any]:
    now = [start]
    return now, lambda: now[0]


def test_ordinary_messages_over_the_cap_are_dropped_logged_and_followed_by_one_notice(
    pushover: Server, ssm: SSM, cap: Cap, caplog: pytest.LogCaptureFixture
) -> None:
    now, clock = clock_at(NOW)
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=cap, clock=clock)
    with ssm[1]:
        for number in range(10):
            sender.process(event(number, False))
        for number in range(10, 14):
            now[0] += 1
            sender.process(event(number, False))
    titles = [seen.form["title"] for seen in pushover.seen]
    assert titles[:10] == [f"Notice {n}" for n in range(10)]
    assert titles[10:] == ["relay"]
    last = pushover.seen[-1].form
    until = datetime.fromtimestamp(NOW + HOUR, UTC).strftime("%H:%M")
    assert last["message"] == f"ordinary notices are being dropped until {until} UTC"
    assert last["priority"] == "0"
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(lines) == 4
    assert all(line.startswith("a notice was dropped") for line in lines)
    assert all("Notice" not in line for line in lines)


def test_an_urgent_drop_has_its_own_log_line_and_a_priority_one_notice(
    pushover: Server, ssm: SSM, cap: Cap, caplog: pytest.LogCaptureFixture
) -> None:
    now, clock = clock_at(NOW)
    fill_hour(cap, NOW - 100)
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=cap, clock=clock)
    with ssm[1]:
        sender.process(event(1, True))
    (told,) = pushover.seen
    assert told.form["priority"] == "1"
    assert "urgent ones too" in told.form["message"]
    (line,) = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert line.startswith("a notice was dropped: an urgent notice")
    assert now[0] == NOW


def test_the_day_notice_names_the_date(pushover: Server, ssm: SSM, cap: Cap) -> None:
    for hour in range(10):
        for number in range(20):
            cap.admit(True, NOW + hour * HOUR + number)
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=cap, clock=lambda: float(NOW + 10 * HOUR + 100))
    with ssm[1]:
        sender.process(event(1, True))
    (told,) = pushover.seen
    when = datetime.fromtimestamp(NOW + DAY, UTC)
    assert told.form["message"].endswith(f"{when:%H:%M} UTC on {when.day} {when:%b}")


def test_a_notice_pushover_does_not_take_is_tried_again_by_the_next_drop(
    pushover: Server, ssm: SSM, cap: Cap
) -> None:
    now, clock = clock_at(NOW)
    fill_hour(cap, NOW - 100)
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=cap, clock=clock)
    pushover.reply = Reply(status=500)
    with ssm[1]:
        sender.process(event(1, True))
        assert len(pushover.seen) == 1
        pushover.reply = Reply()
        now[0] += 1
        sender.process(event(2, True))
        assert len(pushover.seen) == 2
        now[0] += 1
        sender.process(event(3, True))
    assert len(pushover.seen) == 2


def test_a_message_pushover_does_not_take_gives_its_slot_back(
    pushover: Server, ssm: SSM, cap: Cap
) -> None:
    pushover.reply = Reply(status=500)
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=cap, clock=lambda: float(NOW))
    with ssm[1], pytest.raises(UndeliveredError):
        sender.process(event(1, False))
    for number in range(10):
        assert admitted(cap, False, NOW + number)
    assert not admitted(cap, False, NOW + 50)


def test_a_slot_that_cannot_be_given_back_does_not_hide_the_refusal(
    pushover: Server, ssm: SSM, dynamodb: Any, table: str, caplog: pytest.LogCaptureFixture
) -> None:
    flaky = Flaky(dynamodb, ReadTimeoutError, after=2)
    pushover.reply = Reply(status=400)
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=Cap(flaky, table), clock=lambda: float(NOW))
    with ssm[1]:
        sender.process(event(1, False))
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].startswith("a notice was dropped")
    assert any("could not be given back" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("failure", [ReadTimeoutError, ConnectTimeoutError])
def test_a_count_that_times_out_lets_the_message_through(
    pushover: Server,
    ssm: SSM,
    dynamodb: Any,
    table: str,
    caplog: pytest.LogCaptureFixture,
    failure: Any,
) -> None:
    flaky = Flaky(dynamodb, failure)
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=Cap(flaky, table))
    with ssm[1]:
        sender.process(event(1, False))
    assert len(pushover.seen) == 1
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_a_count_that_cannot_be_read_lets_the_message_through(
    pushover: Server, ssm: SSM, dynamodb: Any, caplog: pytest.LogCaptureFixture
) -> None:
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=Cap(dynamodb, "no-such-table"))
    with ssm[1]:
        sender.process(event(1, False))
    assert len(pushover.seen) == 1
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
