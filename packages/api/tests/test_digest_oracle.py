"""The digest readers against frozen copies of the readers they replaced, and against the ways a
read can stop: partway, on an object that cannot be read, on a table that never answers."""

import json
import random
import time
from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError
from digest_support import both, bucket_keys, s3_of, stored
from frozen_reads import _fields, _pool, counted, evidence_data
from idp_fixture import FakeIdp
from perf_seed import LAST_MONTH, seed
from spend_fixture import NOW_MONTH, evidence, keep

import s3_server
from api_server import silent_server
from records_fixture import make_attempt
from relay_domain.money import format_usd, from_nanos
from relay_store.backend import Backend
from relay_store.calls import counting, watch
from relay_store.errors import StoreError
from relay_store.evidence import FAILED, PROVISIONAL_DETAIL, UNAVAILABLE, Found
from relay_store.evidence_digest import DigestedEvidence, DynamoDigests

pytestmark = pytest.mark.docker

RUNS = 4
Ask = Callable[..., tuple[str, str]]


@pytest.fixture
def pair(cloud: Backend, idp: FakeIdp) -> Iterator[Ask]:
    with both(cloud, idp) as ask:
        yield ask


def usd(nanos: int) -> str:
    return format_usd(from_nanos(nanos))


def check_budget(cloud: Backend, ask: Ask) -> None:
    """The digest server's /budget agrees with the frozen counting over the store as it is."""
    for month in (NOW_MONTH, LAST_MONTH, "2026-01"):
        body = json.loads(ask(f"/budget?month={month}")[1])
        items, unusable = counted(cloud.evidence, month, NOW_MONTH)
        assert body["settled_usd"] == usd(sum(i.ledger_nanos for i in items))
        assert body["held_usd"] == usd(sum(i.held_nanos for i in items))
        assert body["attempts"] == len(items)
        assert body["unusable"] == unusable
        models = Counter(i.model for i in items)
        assert {row["model"]: row["attempts"] for row in body["by_model"]} == dict(models)
        for row in body["by_model"]:
            mine = [i for i in items if i.model == row["model"]]
            assert row["settled_usd"] == usd(sum(i.ledger_nanos for i in mine))
            assert row["held_usd"] == usd(sum(i.held_nanos for i in mine))


def check_report(cloud: Backend, ask: Ask, run_id: str) -> None:
    """The digest server's report agrees with the frozen cells, costs and escalation pool."""
    full = ask(f"/runs/{run_id}/report")
    body = json.loads(full[1])
    detail = json.loads(ask(f"/runs/{run_id}")[1])
    records = cloud.records
    run = records.run(run_id)
    manifest = cloud.inputs.manifest(run.input_revision)
    held = {record.task_id: record for record in records.tasks(run_id)}
    attempts = {task.id: records.attempts(run_id, task.id) for task in manifest.tasks}
    data = evidence_data(cloud.evidence, run_id)
    metered = {key: _fields(each) for key, each in data.items()}
    for shown in (body, detail):
        for task in shown["tasks"]:
            for attempt in task["attempts"]:
                assert attempt["evidence"] == metered.get((task["id"], attempt["attempt_id"]))
    block = manifest.execution.escalation
    if block is None:
        assert "escalation" not in body
        return
    pooled = _pool(manifest, block, attempts, held, data, metered, run_id)
    for shown in (body, detail):
        assert shown["escalation"] == pooled["run"]
        for task in shown["tasks"]:
            assert task["escalation"] == pooled["tasks"][task["id"]]


def check_all(cloud: Backend, ask: Ask, runs: list[str]) -> None:
    check_budget(cloud, ask)
    for run in runs:
        check_report(cloud, ask, run)


def test_every_state_agrees_with_the_frozen_readers(cloud: Backend, pair: Ask) -> None:
    runs = seed(cloud, RUNS)
    check_all(cloud, pair, runs)
    check_all(cloud, pair, runs)
    run = runs[0]
    task = cloud.records.tasks(run)[0]
    make_attempt(cloud.records, task, 9)
    keep(cloud, evidence(run, task.task_id, 9, settled="0.25", detail=PROVISIONAL_DETAIL))
    check_all(cloud, pair, runs)
    keep(cloud, evidence(run, task.task_id, 9, settled="0.75", held="0.1"))
    check_all(cloud, pair, runs)
    bare = {"run_id": run, "task_id": task.task_id, "attempt_id": f"{task.task_id}-8", "turns": 2}
    make_attempt(cloud.records, task, 8)
    cloud.evidence.write(run, task.task_id, f"{task.task_id}-8", json.dumps(bare).encode())
    check_all(cloud, pair, runs)
    key = next(key for key in bucket_keys(cloud) if key.startswith(f"runs/{runs[1]}/"))
    s3_of(cloud).client.delete_object(Bucket=s3_of(cloud).bucket, Key=key)
    check_all(cloud, pair, runs)


def test_random_changes_agree_with_the_frozen_readers(cloud: Backend, pair: Ask) -> None:
    runs = seed(cloud, RUNS)
    rng = random.Random(21)
    for step in range(15):
        run = rng.choice(runs)
        keys = [key for key in bucket_keys(cloud) if key.startswith(f"runs/{run}/")]
        kind = rng.choice(["settle", "provisional", "delete", "break", "month"])
        if kind in ("settle", "provisional", "month"):
            _, _, _, task, name = rng.choice(keys).split("/")
            number = int(name.removesuffix(".json").rsplit("-", 1)[1])
            detail = PROVISIONAL_DETAIL if kind == "provisional" else ""
            month = LAST_MONTH if kind == "month" else NOW_MONTH
            keep(
                cloud,
                evidence(
                    run, task, number, settled=f"0.{step + 1:02d}", detail=detail, month=month
                ),
            )
        elif kind == "delete":
            s3_of(cloud).client.delete_object(Bucket=s3_of(cloud).bucket, Key=rng.choice(keys))
        else:
            s3_of(cloud).client.put_object(
                Bucket=s3_of(cloud).bucket, Key=rng.choice(keys), Body=b"{broken"
            )
        check_budget(cloud, pair)
        check_report(cloud, pair, run)


def overwrite_at_get(cloud: Backend, key: str, replacement: bytes) -> Callable[[], None]:
    """Overwrite `key` just before its next GET is sent, after any listing has shown it. Returns
    the function that removes the hook."""
    client = s3_of(cloud).client
    other = s3_server.client_for(str(client.meta.endpoint_url))
    state = {"done": False}

    def hook(params: dict[str, Any], **_: Any) -> None:
        if params.get("Key") == key and not state["done"]:
            state["done"] = True
            other.put_object(Bucket=s3_of(cloud).bucket, Key=key, Body=replacement)

    client.meta.events.register("provide-client-params.s3.GetObject", hook)
    return lambda: client.meta.events.unregister("provide-client-params.s3.GetObject", hook)


def head_etag(cloud: Backend, key: str) -> str:
    return str(s3_of(cloud).client.head_object(Bucket=s3_of(cloud).bucket, Key=key)["ETag"])


def entry_of(cloud: Backend, run: str, task: str, attempt: str) -> dict[str, Any]:
    held = [
        entry
        for item in stored(cloud).values()
        for entry in json.loads(item["digest"]["S"])["e"]
        if (entry["t"], entry["a"]) == (task, attempt) and item["sk"]["S"].startswith(f"{run}#")
    ]
    assert len(held) == 1
    return held[0]  # type: ignore[no-any-return]


@pytest.mark.parametrize("route", ["budget", "report"])
def test_an_object_overwritten_between_the_listing_and_its_get_is_filed_under_the_new_etag(
    cloud: Backend, pair: Ask, route: str
) -> None:
    runs = seed(cloud, 2)
    run = runs[0]
    key = next(key for key in bucket_keys(cloud) if f"/{run}/" in f"/{key}")
    _, _, _, task, name = key.split("/")
    attempt = name.removesuffix(".json")
    number = int(attempt.rsplit("-", 1)[1])
    new = evidence(run, task, number, settled="9.00", held="0.5")
    undo = overwrite_at_get(cloud, key, new.model_dump_json().encode())
    try:
        if route == "budget":
            pair("/budget")
        else:
            pair(f"/runs/{run}/report")
    finally:
        undo()
    filed = entry_of(cloud, run, task, attempt)
    assert filed["e"] == head_etag(cloud, key)
    assert filed["m"]["ledger"] == new.ledger_nanos
    assert filed["m"]["held"] == new.held_nanos
    check_all(cloud, pair, runs)


def consume(reader: DigestedEvidence, run_id: str | None = None) -> int:
    """Read to the end as a route does: an object that cannot be read raises."""
    count = 0
    for item in reader.read(run_id):
        if isinstance(item, Found) and item.reason in (UNAVAILABLE, FAILED):
            raise StoreError("some records of what was done could not be read")
        count += 1
    return count


def filed_runs(cloud: Backend) -> set[str]:
    return {sk.split("#")[0] for sk in stored(cloud)}


def test_a_read_that_stops_partway_leaves_its_finished_runs_and_the_next_reads_the_rest(
    cloud: Backend,
) -> None:
    runs = seed(cloud, RUNS)
    watch(s3_of(cloud).client, "s3")
    reader = cloud.digested
    assert reader is not None
    started: list[str] = []
    items = reader.read()
    for item in items:
        if item.run_id and item.run_id not in started:
            started.append(item.run_id)
        if len(started) == 3:
            break
    items.close()
    assert started == sorted(runs)[:3]
    assert filed_runs(cloud) == set(started[:2])
    keys = bucket_keys(cloud)
    unfinished = sum(f"/{run}/" in f"/{key}" for key in keys for run in sorted(runs)[2:])
    strays = sum(
        "stray-1" in key or "stray-2" in key
        for key in keys
        if any(f"/{run}/" in f"/{key}" for run in started[:2])
    )
    with counting() as calls:
        consume(reader)
    assert calls.count["s3"] == 1 + unfinished + strays
    assert filed_runs(cloud) == set(runs)


def test_nothing_is_filed_for_a_run_with_an_object_that_cannot_be_read(cloud: Backend) -> None:
    runs = sorted(seed(cloud, RUNS))
    broken = runs[1]
    client = s3_of(cloud).client

    def refuse(params: dict[str, Any], **_: Any) -> None:
        if f"runs/{broken}/" in str(params.get("Key")):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")

    client.meta.events.register("provide-client-params.s3.GetObject", refuse)
    reader = cloud.digested
    assert reader is not None
    try:
        with pytest.raises(StoreError):
            consume(reader)
    finally:
        client.meta.events.unregister("provide-client-params.s3.GetObject", refuse)
    assert filed_runs(cloud) == {runs[0]}
    assert consume(reader) > 0
    assert filed_runs(cloud) == set(runs)


def test_a_table_that_never_answers_holds_a_read_for_about_a_second_and_a_half(
    cloud: Backend,
) -> None:
    seed(cloud, 2)
    plain = len(list(cloud.evidence.read_every()))
    with silent_server() as url:
        client = boto3.client(
            "dynamodb",
            endpoint_url=url,
            region_name="us-east-1",
            aws_access_key_id="x",
            aws_secret_access_key="y",
            config=Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2}),
        )
        slow = DigestedEvidence(s3_of(cloud), DynamoDigests("none", client))
        started = time.monotonic()
        loaded = slow.digests.load(None)
        waited = time.monotonic() - started
        assert loaded.failed
        assert 1.0 < waited < 2.5
        assert consume(slow) == plain
    assert not stored(cloud)
