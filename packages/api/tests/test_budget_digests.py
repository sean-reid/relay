"""GET /budget with and without digests: the same body in every state the store can be in."""

import json
import logging
import random
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import pytest
from botocore.exceptions import ClientError
from digest_support import both, bucket_keys, s3_of
from idp_fixture import FakeIdp
from perf_seed import DAMAGED_RUNS, LAST_MONTH, seed
from spend_fixture import NOW_MONTH, evidence, keep

import s3_server
from api_server import call, make_app, serve
from relay_store.backend import Backend
from relay_store.evidence_digest import PARTITION, VERSION, DigestedEvidence, DynamoDigests
from relay_store.evidence_s3 import S3Evidence

pytestmark = pytest.mark.docker

RUNS = 4
PATHS = ("/budget", f"/budget?month={LAST_MONTH}", "/budget?month=2026-01")


@pytest.fixture
def pair(cloud: Backend, idp: FakeIdp) -> Iterator[Callable[[str], tuple[str, str]]]:
    with both(cloud, idp) as ask:
        yield ask


def same(ask: Callable[[str], tuple[str, str]]) -> dict[str, Any]:
    """Every budget path gives the same bytes both ways; returns the current month's body."""
    for path in PATHS:
        full, digested = ask(path)
        assert digested == full, path
    return json.loads(ask("/budget")[1])  # type: ignore[no-any-return]


def stored(cloud: Backend) -> dict[str, dict[str, Any]]:
    """The digest items in the table by sort key."""
    client = cloud.records.client  # type: ignore[attr-defined]
    items = client.query(
        TableName=cloud.records.table_name,  # type: ignore[attr-defined]
        ConsistentRead=True,
        KeyConditionExpression="pk = :p",
        ExpressionAttributeValues={":p": {"S": PARTITION}},
    )["Items"]
    return {item["sk"]["S"]: item for item in items}


def put_item(cloud: Backend, sort_key: str, text: str) -> None:
    cloud.records.client.put_item(  # type: ignore[attr-defined]
        TableName=cloud.records.table_name,  # type: ignore[attr-defined]
        Item={"pk": {"S": PARTITION}, "sk": {"S": sort_key}, "digest": {"S": text}},
    )


def test_cold_then_warm_then_a_new_attempt(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, RUNS)
    cold = same(pair)
    assert len(stored(cloud)) == RUNS
    assert same(pair) == cold
    keep(cloud, evidence(runs[0], "late", 1, settled="1.25", held="0.5"))
    after = same(pair)
    assert after["attempts"] == cold["attempts"] + 1
    assert after["unusable"] == cold["unusable"]


def test_a_record_settled_under_the_same_key_counts_its_new_bytes(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    run = seed(cloud, RUNS)[0]
    keep(cloud, evidence(run, "held", 1, settled="0", held="2.00"))
    before = same(pair)
    keep(cloud, evidence(run, "held", 1, settled="1.50", held="0"))
    after = same(pair)
    assert after["held_usd"] != before["held_usd"]
    assert after["attempts"] == before["attempts"]


def test_a_deleted_object_stops_counting_and_its_entry_is_dropped(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, RUNS)
    before = same(pair)
    key = next(key for key in bucket_keys(cloud) if key.startswith(f"runs/{runs[1]}/"))
    cloud.evidence.client.delete_object(Bucket=cloud.evidence.bucket, Key=key)  # type: ignore[attr-defined]
    after = same(pair)
    assert after["attempts"] == before["attempts"] - 1
    _, run, _, task, name = key.split("/")
    held = json.loads(stored(cloud)[f"{run}#000"]["digest"]["S"])["e"]
    assert (task, name.removesuffix(".json")) not in {(entry["t"], entry["a"]) for entry in held}


def test_a_run_whose_objects_are_all_gone_loses_its_items(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, RUNS)
    same(pair)
    for key in bucket_keys(cloud):
        if key.startswith(f"runs/{runs[0]}/"):
            cloud.evidence.client.delete_object(Bucket=cloud.evidence.bucket, Key=key)  # type: ignore[attr-defined]
    same(pair)
    assert not [sk for sk in stored(cloud) if sk.startswith(f"{runs[0]}#")]
    assert len(stored(cloud)) == RUNS - 1


def test_damaged_objects_are_never_filed_and_count_as_before(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, RUNS)
    body = same(pair)
    damaged = runs[DAMAGED_RUNS[0]]
    assert body["unusable"] >= 2
    filed = json.loads(stored(cloud)[f"{damaged}#000"]["digest"]["S"])["e"]
    assert not {"stray-1", "stray-2"} & {entry["t"] for entry in filed}
    cloud.evidence.client.put_object(  # type: ignore[attr-defined]
        Bucket=cloud.evidence.bucket,  # type: ignore[attr-defined]
        Key=f"runs/{runs[0]}/evidence/big/big-1.json",
        Body=b'{"x":"' + b"a" * (1 << 20) + b'"}',
    )
    assert same(pair)["unusable"] == body["unusable"] + 1
    assert "big-1" not in stored(cloud)[f"{runs[0]}#000"]["digest"]["S"]


def test_a_model_that_refuses_a_record_is_filed_as_refused(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, RUNS)
    before = same(pair)
    bare = {"run_id": runs[0], "task_id": "bare", "attempt_id": "bare-1", "ledger_nanos": 5}
    cloud.evidence.write(runs[0], "bare", "bare-1", json.dumps(bare).encode())
    after = same(pair)
    assert after["unusable"] == before["unusable"] + 1
    filed = json.loads(stored(cloud)[f"{runs[0]}#000"]["digest"]["S"])["e"]
    assert [entry["m"]["ok"] for entry in filed if entry["t"] == "bare"] == [False]


def test_records_without_a_month_count_toward_the_current_month_only(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, RUNS)
    keep(cloud, evidence(runs[0], "stamped-none", 1, settled="3.00", month=None))
    now, last = same(pair), json.loads(pair(f"/budget?month={LAST_MONTH}")[1])
    assert now["month"] == NOW_MONTH
    assert last["settled_usd"] != now["settled_usd"]


def test_evidence_that_cannot_be_read_is_a_503_both_ways(cloud: Backend, idp: FakeIdp) -> None:
    seed(cloud, 2)
    away = S3Evidence("bucket", s3_server.client_for(s3_server.closed_endpoint()))
    shut = replace(cloud, evidence=away, digested=DigestedEvidence(away, cloud.digested.digests))  # type: ignore[union-attr]
    with serve(make_app(shut, idp)) as url:
        response = call(url, idp, "GET", "/budget")
    assert response.status_code == 503, response.text


def test_random_changes_between_requests_never_change_the_total(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, RUNS)
    rng = random.Random(7)
    same(pair)
    for step in range(30):
        keys = bucket_keys(cloud)
        run = rng.choice(runs)
        kind = rng.choice(["add", "settle", "delete", "break", "month", "none", "nothing"])
        if kind == "add":
            keep(cloud, evidence(run, f"extra-{step}", 1, settled=f"0.{rng.randint(1, 99):02d}"))
        elif kind in ("settle", "month", "none") and keys:
            key = rng.choice([key for key in keys if "/evidence/" in key and "stray" not in key])
            _, run_id, _, task, name = key.split("/")
            number = int(name.removesuffix(".json").rsplit("-", 1)[1])
            month = {"settle": NOW_MONTH, "month": LAST_MONTH, "none": None}[kind]
            item = evidence(
                run_id, task, number, settled=f"0.{rng.randint(1, 99):02d}", month=month
            )
            keep(cloud, item)
        elif kind == "delete" and keys:
            cloud.evidence.client.delete_object(  # type: ignore[attr-defined]
                Bucket=cloud.evidence.bucket,  # type: ignore[attr-defined]
                Key=rng.choice(keys),
            )
        elif kind == "break" and keys:
            key = rng.choice(keys)
            cloud.evidence.client.put_object(  # type: ignore[attr-defined]
                Bucket=cloud.evidence.bucket,  # type: ignore[attr-defined]
                Key=key,
                Body=b"{broken",
            )
        same(pair)


def totals(cloud: Backend, idp: FakeIdp, digests: bool) -> str:
    with serve(make_app(cloud, idp, digests=digests)) as url:
        return "".join(call(url, idp, "GET", path).text for path in PATHS)


def test_no_interleaving_of_two_readers_leaves_a_wrong_total(cloud: Backend, idp: FakeIdp) -> None:
    runs = seed(cloud, 2)
    digested = cloud.digested
    assert digested is not None
    rng = random.Random(3)
    for step in range(12):
        slow = DigestedEvidence(digested.evidence, digested.digests)
        fast = DigestedEvidence(digested.evidence, digested.digests)
        first = slow.read()
        for _ in range(rng.randint(1, 40)):
            next(first, None)
        keep(cloud, evidence(rng.choice(runs), f"race-{step % 3}", 1, settled=f"0.{step + 1:02d}"))
        for _ in fast.read():
            pass
        for _ in first:
            pass
        assert totals(cloud, idp, True) == totals(cloud, idp, False), step


class Throttled(DynamoDigests):
    def _items(self, run_id: str | None) -> Iterator[Any]:
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "Query")

    def save(
        self, run_id: str, documents: list[str], extra: set[int], stop: threading.Event
    ) -> None:
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")


def test_digests_that_cannot_be_read_or_written_change_nothing_and_log_one_line(
    cloud: Backend, idp: FakeIdp, caplog: pytest.LogCaptureFixture
) -> None:
    runs = seed(cloud, 2)
    slow = replace(
        cloud,
        digested=DigestedEvidence(s3_of(cloud), Throttled("t", cloud.records.client)),  # type: ignore[attr-defined]
    )
    with (
        caplog.at_level(logging.WARNING, logger="relay_store.digest"),
        serve(make_app(slow, idp)) as url,
    ):
        body = call(url, idp, "GET", "/budget").text
    assert json.loads(body) == json.loads(call_plain(cloud, idp))
    assert [record.getMessage() for record in caplog.records]
    assert not any(run in record.getMessage() for record in caplog.records for run in runs)


def call_plain(cloud: Backend, idp: FakeIdp) -> str:
    with serve(make_app(cloud, idp, digests=False)) as url:
        return call(url, idp, "GET", "/budget").text


def test_a_write_that_fails_is_logged_without_ids(
    cloud: Backend, idp: FakeIdp, caplog: pytest.LogCaptureFixture
) -> None:
    runs = seed(cloud, 2)

    class FailingWrites(DynamoDigests):
        def save(
            self, run_id: str, documents: list[str], extra: set[int], stop: threading.Event
        ) -> None:
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "PutItem")

    broken = replace(
        cloud,
        digested=DigestedEvidence(
            s3_of(cloud),
            FailingWrites(cloud.records.table_name, cloud.records.client),  # type: ignore[attr-defined]
        ),
    )
    with (
        caplog.at_level(logging.WARNING, logger="relay_store.digest"),
        serve(make_app(broken, idp)) as url,
    ):
        body = call(url, idp, "GET", "/budget").text
    assert json.loads(body) == json.loads(call_plain(cloud, idp))
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert "ClientError" in messages[0]
    assert not any(run in messages[0] for run in runs)
    assert not stored(cloud)


@contextmanager
def tampered(cloud: Backend, edit: Callable[[str, dict[str, Any]], str]) -> Iterator[str]:
    """Replace the first digest item's text with `edit` of it and yield its sort key."""
    sort_key, item = next(iter(stored(cloud).items()))
    put_item(cloud, sort_key, edit(sort_key, json.loads(item["digest"]["S"])))
    yield sort_key


def mend_check(
    cloud: Backend,
    pair: Callable[[str], tuple[str, str]],
    edit: Callable[[str, dict[str, Any]], str],
) -> None:
    seed(cloud, 2)
    good = same(pair)
    with tampered(cloud, edit) as sort_key:
        assert same(pair) == good
    again = json.loads(stored(cloud)[sort_key]["digest"]["S"])
    assert again["v"] == VERSION
    assert again["e"]


@pytest.mark.parametrize(
    "edit",
    [
        lambda sk, doc: "not json",
        lambda sk, doc: json.dumps({**doc, "v": "0.old"}),
        lambda sk, doc: json.dumps({**doc, "e": [*doc["e"][:-1], {"t": "x"}]}),
        lambda sk, doc: json.dumps({**doc, "extra": 1}),
        lambda sk, doc: json.dumps(doc["e"]),
        lambda sk, doc: json.dumps({**doc, "e": [{**doc["e"][0], "e": '"stale"'}, *doc["e"][1:]]}),
        lambda sk, doc: json.dumps(
            {**doc, "e": [{**doc["e"][0], "m": {**doc["e"][0]["m"], "ledger": "9"}}, *doc["e"][1:]]}
        ),
        lambda sk, doc: json.dumps({**doc, "pad": "x" * 350_000}),
    ],
    ids=["text", "version", "entry", "extra", "shape", "etag", "figure type", "too big"],
)
def test_a_damaged_digest_item_is_ignored_and_replaced(
    cloud: Backend,
    pair: Callable[[str], tuple[str, str]],
    edit: Callable[[str, dict[str, Any]], str],
) -> None:
    mend_check(cloud, pair, edit)


def test_digest_items_are_invisible_to_the_readers_of_the_table(
    cloud: Backend, pair: Callable[[str], tuple[str, str]]
) -> None:
    runs = seed(cloud, RUNS)
    before = cloud.records.runs(50, None)
    same(pair)
    assert stored(cloud)
    assert cloud.records.runs(50, None) == before
    client = cloud.records.client  # type: ignore[attr-defined]
    table = cloud.records.table_name  # type: ignore[attr-defined]
    for partition in ("RUNS", "QUESTIONS"):
        page = client.query(
            TableName=table,
            IndexName="gsi1",
            KeyConditionExpression="gsi1pk = :p",
            ExpressionAttributeValues={":p": {"S": partition}},
        )
        assert all(item["pk"]["S"] != PARTITION for item in page["Items"])
    assert all("gsi1pk" not in item for item in stored(cloud).values())
    for run in runs:
        found = client.query(
            TableName=table,
            ConsistentRead=True,
            KeyConditionExpression="pk = :p",
            ExpressionAttributeValues={":p": {"S": f"RUN#{run}"}},
        )["Items"]
        assert not any("digest" in item for item in found)
