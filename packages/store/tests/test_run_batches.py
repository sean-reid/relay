from typing import Any, cast

from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_store.dynamo import DynamoRecords
from relay_store.records import Records


class Watched:
    """A client that records each batch read and, if asked, hands back part of it unprocessed."""

    def __init__(self, client: Any, keep: int | None = None) -> None:
        self.client = client
        self.keep = keep
        self.sizes: list[int] = []

    def batch_get_item(self, **request: Any) -> Any:
        (table, wanted), *_ = request["RequestItems"].items()
        keys = wanted["Keys"]
        self.sizes.append(len(keys))
        if self.keep is None or len(keys) <= self.keep:
            return self.client.batch_get_item(**request)
        taken = {table: {**wanted, "Keys": keys[: self.keep]}}
        answer = self.client.batch_get_item(RequestItems=taken)
        answer["UnprocessedKeys"] = {table: {**wanted, "Keys": keys[self.keep :]}}
        return answer

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)


def ids(count: int) -> list[str]:
    return [f"0194f5a0-0000-7000-8000-{number:012d}" for number in range(1, count + 1)]


def test_more_than_100_ids_are_read_in_batches_of_at_most_100(
    dynamodb: Any, table: str, bundle: Bundle
) -> None:
    real = DynamoRecords(table, dynamodb)
    made = [submit_run(real, bundle, key=f"key-{n}") for n in range(3)]
    watched = Watched(dynamodb)
    found = DynamoRecords(table, cast(Any, watched)).runs_by_id([*ids(250), *made])
    assert sorted(found) == sorted(made)
    assert watched.sizes == [100, 100, 53]


def test_keys_the_table_leaves_unprocessed_are_asked_for_again(
    dynamodb: Any, table: str, bundle: Bundle
) -> None:
    real: Records = DynamoRecords(table, dynamodb)
    made = [submit_run(real, bundle, key=f"key-{n}") for n in range(5)]
    watched = Watched(dynamodb, keep=2)
    found = DynamoRecords(table, cast(Any, watched)).runs_by_id(made)
    assert sorted(found) == sorted(made)
    assert watched.sizes == [5, 3, 1]
