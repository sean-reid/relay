"""The daily count of paid asks, over the file store and DynamoDB."""

import threading

from relay_store.records import Records

DAY = "2026-12-13"


def test_an_owner_takes_asks_up_to_the_limit_and_the_next_is_refused(records: Records) -> None:
    taken = [records.take_ask("owner-a", DAY, 3) for _ in range(5)]
    assert taken == [1, 2, 3, None, None]


def test_a_limit_of_zero_refuses_the_first_ask_of_a_day(records: Records) -> None:
    assert records.take_ask("owner-a", DAY, 0) is None


def test_each_owner_and_each_day_counts_on_its_own(records: Records) -> None:
    assert records.take_ask("owner-a", DAY, 1) == 1
    assert records.take_ask("owner-a", DAY, 1) is None
    assert records.take_ask("owner-b", DAY, 1) == 1
    assert records.take_ask("owner-a", "2026-12-14", 1) == 1


def test_cost_added_to_a_day_does_not_change_the_count(records: Records) -> None:
    assert records.take_ask("owner-a", DAY, 2) == 1
    records.add_ask_cost("owner-a", DAY, 21_420)
    records.add_ask_cost("owner-a", DAY, 100)
    assert records.take_ask("owner-a", DAY, 2) == 2
    assert records.take_ask("owner-a", DAY, 2) is None


def test_asks_at_once_never_take_more_than_the_limit(records: Records) -> None:
    results: list[int | None] = []
    lock = threading.Lock()

    def ask() -> None:
        found = records.take_ask("owner-a", DAY, 5)
        with lock:
            results.append(found)

    threads = [threading.Thread(target=ask) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(item for item in results if item is not None) == [1, 2, 3, 4, 5]
    assert results.count(None) == 7
