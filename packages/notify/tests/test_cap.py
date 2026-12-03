"""The forwarding cap against DynamoDB Local: budgets, windows, the one notice, and two calls at once."""

import logging
import threading
from datetime import UTC, datetime
from typing import Any

import pytest
from pushover_server import Reply, Server
from pushover_server import pushover as pushover

from notify_support import notifier, read_secrets, record
from relay_domain.pushover import UndeliveredError
from relay_notify.cap import (
    DAY,
    HOUR,
    PARTITION,
    PER_DAY,
    PER_HOUR,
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


def test_a_message_is_admitted_and_counted_under_the_notify_partition(
    cap: Cap, dynamodb: Any, table: str
) -> None:
    assert cap.admit(False, NOW) == Admitted(NOW)
    (item,) = dynamodb.scan(TableName=table)["Items"]
    assert item["pk"] == {"S": PARTITION}
    assert item["ordinary"] == {"L": [{"N": str(NOW)}]}
    assert item["urgent"] == {"L": []}


def test_an_hour_takes_30_and_the_31st_waits_for_the_oldest_to_age_out(cap: Cap) -> None:
    for number in range(PER_HOUR):
        assert admitted(cap, True, NOW + number)
    assert cap.admit(True, NOW + 100) == Dropped(NOW + HOUR, True)
    assert cap.admit(True, NOW + HOUR - 1) == Dropped(NOW + HOUR, False)
    assert cap.admit(True, NOW + HOUR) == Admitted(NOW + HOUR)


def test_ordinary_messages_get_ten_an_hour_so_urgent_ones_keep_twenty(cap: Cap) -> None:
    for number in range(10):
        assert admitted(cap, False, NOW + number)
    assert not admitted(cap, False, NOW + 20)
    assert not admitted(cap, False, NOW + 21)
    for number in range(20):
        assert admitted(cap, True, NOW + 30 + number)
    assert not admitted(cap, True, NOW + 60)


def test_a_flood_of_ordinary_messages_never_costs_an_urgent_one_its_place(cap: Cap) -> None:
    results = [admitted(cap, False, NOW + number) for number in range(100)]
    assert results.count(True) == 10
    assert all(admitted(cap, True, NOW + 100 + number) for number in range(20))


def test_an_urgent_message_is_dropped_only_when_the_hour_is_full(cap: Cap) -> None:
    for number in range(20):
        assert admitted(cap, True, NOW + number)
    for number in range(10):
        assert admitted(cap, False, NOW + 20 + number)
    assert not admitted(cap, True, NOW + 40)
    assert not admitted(cap, False, NOW + 41)


def test_the_notice_that_notices_are_dropped_is_for_one_caller_once_per_window(cap: Cap) -> None:
    for number in range(PER_HOUR):
        cap.admit(True, NOW + number)
    first = cap.admit(True, NOW + 100)
    assert isinstance(first, Dropped)
    assert first.announce
    for later in (101, 200, HOUR - 1):
        again = cap.admit(True, NOW + later)
        assert isinstance(again, Dropped)
        assert not again.announce


def test_a_cap_that_trips_again_in_a_later_window_has_its_own_notice(cap: Cap) -> None:
    for number in range(PER_HOUR):
        cap.admit(True, NOW + number)
    assert cap.admit(True, NOW + 100) == Dropped(NOW + HOUR, True)
    later = NOW + HOUR + 1000
    for number in range(PER_HOUR):
        cap.admit(True, later + number)
    assert cap.admit(True, later + 100) == Dropped(later + HOUR, True)


def test_a_day_takes_200_urgent_ones_and_then_waits_for_the_oldest_to_age_out(cap: Cap) -> None:
    for hour in range(PER_DAY // 20):
        for number in range(20):
            assert admitted(cap, True, NOW + hour * HOUR + number)
    over = NOW + 10 * HOUR + 100
    assert cap.admit(True, over) == Dropped(NOW + DAY, True)
    assert not admitted(cap, True, over + 1)
    assert admitted(cap, True, NOW + DAY)


def test_a_day_takes_70_ordinary_ones_and_still_takes_an_urgent_one(cap: Cap) -> None:
    for hour in range(7):
        for number in range(10):
            assert admitted(cap, False, NOW + hour * HOUR + number)
    over = NOW + 7 * HOUR + 100
    assert cap.admit(False, over) == Dropped(NOW + DAY, True)
    assert admitted(cap, True, over + 1)


def test_a_slot_given_back_can_be_taken_again(cap: Cap) -> None:
    for number in range(10):
        cap.admit(False, NOW + number)
    assert not admitted(cap, False, NOW + 20)
    cap.release(False, NOW + 3)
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


def test_callers_at_once_announce_exactly_once(dynamodb: Any, table: str) -> None:
    filler = Cap(dynamodb, table)
    for number in range(PER_HOUR):
        filler.admit(True, NOW + number)
    told: list[bool] = []

    def work() -> None:
        try:
            result = Cap(dynamodb, table).admit(True, NOW + 100)
        except CapBusyError:
            return
        assert isinstance(result, Dropped)
        told.append(result.announce)

    run_together(8, work)
    assert told.count(True) == 1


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


def test_a_message_over_the_cap_is_dropped_logged_and_followed_by_one_notice(
    pushover: Server, ssm: SSM, cap: Cap, caplog: pytest.LogCaptureFixture
) -> None:
    clock = [float(NOW)]
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=cap, clock=lambda: clock[0])
    with ssm[1]:
        for number in range(10):
            sender.process(event(number, False))
        assert len(pushover.seen) == 10
        for number in range(10, 14):
            clock[0] += 1
            sender.process(event(number, False))
    titles = [seen.form["title"] for seen in pushover.seen]
    assert titles[:10] == [f"Notice {n}" for n in range(10)]
    assert titles[10:] == ["relay"]
    last = pushover.seen[-1].form
    until = datetime.fromtimestamp(NOW + HOUR, UTC).strftime("%H:%M")
    assert last["message"] == f"notices are being dropped until {until} UTC"
    assert last["priority"] == "1"
    dropped = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(dropped) == 4
    assert all(r.getMessage().startswith("a notice was dropped") for r in dropped)
    assert all("Notice" not in r.getMessage() for r in dropped)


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


def test_a_count_that_cannot_be_read_lets_the_message_through(
    pushover: Server, ssm: SSM, dynamodb: Any, caplog: pytest.LogCaptureFixture
) -> None:
    read_secrets(ssm[1])
    sender = notifier(ssm, pushover.base_url, cap=Cap(dynamodb, "no-such-table"))
    with ssm[1]:
        sender.process(event(1, False))
    assert len(pushover.seen) == 1
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
