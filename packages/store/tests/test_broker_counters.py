import threading
from typing import Any

import pytest

from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_broker import (
    HOURLY,
    PARTITION,
    RUN,
    BrokerCounters,
    Counters,
    Slot,
)
from relay_store.errors import StoreError

NOW = 1_800_000_000
RUN_SECONDS = 600
WINDOW = 3600


def slot(counters: BrokerCounters, run_id: str, now: int = NOW, limit: int = 20) -> Slot | str:
    return counters.reserve(run_id, now, RUN_SECONDS, limit, WINDOW)


def take(counters: BrokerCounters, run_id: str, now: int = NOW, limit: int = 20) -> str | None:
    got = slot(counters, run_id, now, limit)
    return None if isinstance(got, Slot) else got


@pytest.fixture
def counters(dynamo: DynamoRecords) -> BrokerCounters:
    return BrokerCounters(dynamo)


def items(dynamo: DynamoRecords) -> list[dict[str, Any]]:
    found = dynamo.client.scan(TableName=dynamo.table_name)["Items"]
    return [item for item in found if item["pk"]["S"] == PARTITION]


def test_nothing_is_counted_before_the_first_slot(counters: BrokerCounters) -> None:
    assert counters.read("run-one") == Counters(None, ())


def test_a_slot_is_recorded_for_the_run_and_the_hour(counters: BrokerCounters) -> None:
    assert take(counters, "run-one") is None
    assert counters.read("run-one") == Counters(NOW, (NOW,))
    assert counters.read("run-two") == Counters(None, (NOW,))


def test_a_run_has_one_slot_per_window(counters: BrokerCounters) -> None:
    assert take(counters, "run-one") is None
    assert take(counters, "run-one", NOW + RUN_SECONDS - 1) == RUN
    assert take(counters, "run-one", NOW + RUN_SECONDS) is None
    assert counters.read("run-one").stamps == (NOW, NOW + RUN_SECONDS)


def test_a_slot_refused_for_the_run_is_not_counted_for_the_hour(counters: BrokerCounters) -> None:
    take(counters, "run-one")
    take(counters, "run-one", NOW + 1)
    assert counters.read("run-one").stamps == (NOW,)


def test_the_hour_is_shared_by_every_run(counters: BrokerCounters) -> None:
    for number in range(3):
        assert take(counters, f"run-{number}", limit=3) is None
    assert take(counters, "run-late", limit=3) == HOURLY
    assert counters.read("run-late") == Counters(None, (NOW, NOW, NOW))


def test_a_slot_frees_when_its_token_is_an_hour_old(counters: BrokerCounters) -> None:
    for number in range(3):
        take(counters, f"run-{number}", NOW + number, limit=3)
    assert take(counters, "run-late", NOW + WINDOW + 1, limit=3) is None
    assert counters.read("run-late").stamps == (NOW + 2, NOW + WINDOW + 1)


def test_the_items_sit_under_one_partition_and_are_not_listed_as_runs(
    counters: BrokerCounters, dynamo: DynamoRecords
) -> None:
    take(counters, "run-one")
    found = items(dynamo)
    assert sorted(item["sk"]["S"] for item in found) == ["HOURLY", "RUN#run-one"]
    assert all(set(item) <= {"pk", "sk", "at", "stamps"} for item in found)
    assert dynamo.runs().runs == ()


def test_a_damaged_item_is_an_error_not_a_free_slot(
    counters: BrokerCounters, dynamo: DynamoRecords
) -> None:
    take(counters, "run-one")
    dynamo.client.put_item(
        TableName=dynamo.table_name,
        Item={"pk": {"S": PARTITION}, "sk": {"S": "HOURLY"}, "stamps": {"S": "x"}},
    )
    with pytest.raises(StoreError):
        counters.read("run-two")
    with pytest.raises(StoreError):
        take(counters, "run-two")


def test_two_invocations_at_once_cannot_both_take_the_last_slot(
    dynamo: DynamoRecords, counters: BrokerCounters
) -> None:
    take(counters, "run-0", limit=2)
    outcomes: list[str | None] = []
    failures: list[Exception] = []
    start = threading.Barrier(4)

    def attempt(number: int) -> None:
        mine = BrokerCounters(dynamo)
        start.wait()
        try:
            outcomes.append(take(mine, f"rival-{number}", limit=2))
        except StoreError as error:
            failures.append(error)

    threads = [threading.Thread(target=attempt, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count(None) <= 1
    assert len(counters.read("run-0").stamps) <= 2
    assert len(outcomes) + len(failures) == 4


def put(dynamo: DynamoRecords, sk: str, **attributes: Any) -> None:
    dynamo.client.put_item(
        TableName=dynamo.table_name,
        Item={"pk": {"S": PARTITION}, "sk": {"S": sk}, **attributes},
    )


def test_a_run_time_in_the_future_is_ignored_and_replaced(
    counters: BrokerCounters, dynamo: DynamoRecords
) -> None:
    put(dynamo, "RUN#run-one", at={"N": str(NOW + 10**6)})
    assert counters.read("run-one").run_at == NOW + 10**6
    assert take(counters, "run-one") is None
    assert counters.read("run-one").run_at == NOW


def test_hourly_stamps_in_the_future_are_ignored_and_dropped_on_the_next_write(
    counters: BrokerCounters, dynamo: DynamoRecords
) -> None:
    forged = [{"N": str(NOW + 10**6)}] * 50
    put(dynamo, "HOURLY", stamps={"L": forged})
    assert take(counters, "run-one", limit=3) is None
    assert counters.read("run-one").stamps == (NOW,)


def test_a_stamp_within_the_slack_of_now_still_counts(counters: BrokerCounters) -> None:
    assert take(counters, "run-one", NOW + 59, limit=1) is None
    assert take(counters, "run-two", NOW, limit=1) == HOURLY


def test_a_slot_given_back_frees_the_run_and_the_hour(counters: BrokerCounters) -> None:
    first = slot(counters, "run-one", limit=1)
    assert isinstance(first, Slot)
    assert take(counters, "run-one", NOW + 1, limit=1) == HOURLY
    assert counters.release("run-one", first) is True
    assert counters.read("run-one") == Counters(0, ())
    assert take(counters, "run-one", NOW + 2, limit=1) is None


def test_a_slot_given_back_restores_the_runs_previous_time(counters: BrokerCounters) -> None:
    take(counters, "run-one", NOW)
    second = slot(counters, "run-one", NOW + RUN_SECONDS)
    assert isinstance(second, Slot)
    assert second.run_at == NOW
    counters.release("run-one", second)
    assert counters.read("run-one") == Counters(NOW, (NOW,))


def test_giving_back_does_not_undo_a_later_taker_of_the_same_run(
    counters: BrokerCounters,
) -> None:
    first = slot(counters, "run-one")
    assert isinstance(first, Slot)
    later = slot(counters, "run-one", NOW + RUN_SECONDS)
    assert isinstance(later, Slot)
    counters.release("run-one", first)
    assert counters.read("run-one").run_at == NOW + RUN_SECONDS
    assert counters.read("run-one").stamps == (NOW + RUN_SECONDS,)


def test_a_give_back_that_cannot_be_written_reports_it_and_leaves_the_slot(
    counters: BrokerCounters, dynamo: DynamoRecords, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = slot(counters, "run-one")
    assert isinstance(held, Slot)

    def down(**options: Any) -> Any:
        raise StoreError("the table could not be written")

    monkeypatch.setattr(dynamo.client, "put_item", down)
    assert counters.release("run-one", held) is False
    monkeypatch.undo()
    assert counters.read("run-one") == Counters(NOW, (NOW,))


def test_a_competing_write_between_the_read_and_the_put_leaves_one_winner_and_a_clean_loser(
    dynamo: DynamoRecords, counters: BrokerCounters, monkeypatch: pytest.MonkeyPatch
) -> None:
    rival = BrokerCounters(dynamo)
    real = dynamo.client.put_item
    seen: list[str] = []

    def interleaved(**options: Any) -> Any:
        if not seen and options["Item"]["sk"]["S"] == "HOURLY":
            seen.append("rival")
            assert take(rival, "run-rival", limit=1) is None
        return real(**options)

    monkeypatch.setattr(dynamo.client, "put_item", interleaved)
    assert take(counters, "run-loser", limit=1) == HOURLY
    monkeypatch.undo()
    assert seen == ["rival"]
    assert counters.read("run-rival") == Counters(NOW, (NOW,))
    assert counters.read("run-loser") == Counters(None, (NOW,))


def test_a_run_limit_lost_to_a_race_gives_the_hourly_slot_back(
    dynamo: DynamoRecords, counters: BrokerCounters, monkeypatch: pytest.MonkeyPatch
) -> None:
    rival = BrokerCounters(dynamo)
    real = dynamo.client.put_item
    seen: list[str] = []

    def interleaved(**options: Any) -> Any:
        if not seen and options["Item"]["sk"]["S"] == "RUN#run-one":
            seen.append("rival")
            assert take(rival, "run-one", NOW) is None
        return real(**options)

    monkeypatch.setattr(dynamo.client, "put_item", interleaved)
    assert take(counters, "run-one", NOW) == RUN
    monkeypatch.undo()
    assert seen == ["rival"]
    assert counters.read("run-one") == Counters(NOW, (NOW,))
