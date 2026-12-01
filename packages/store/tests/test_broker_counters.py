import threading
from typing import Any

import pytest

from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_broker import HOURLY, PARTITION, RUN, BrokerCounters, Counters
from relay_store.errors import StoreError

NOW = 1_800_000_000
RUN_SECONDS = 600
WINDOW = 3600


def take(counters: BrokerCounters, run_id: str, now: int = NOW, limit: int = 20) -> str | None:
    return counters.reserve(run_id, now, RUN_SECONDS, limit, WINDOW)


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
