"""What S3Evidence does when the bucket misbehaves, against RustFS with failures injected on the wire."""

import base64
import hashlib
import io
import json
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from botocore.awsrequest import AWSResponse
from urllib3.exceptions import ReadTimeoutError as WireTimeout

import s3_server
from relay_store.errors import StoreError
from relay_store.evidence import FAILED, MAX_EVIDENCE_BYTES, reading
from relay_store.evidence_s3 import S3Evidence
from relay_store.report import evidence_data

RUN = "11111111-2222-4333-8444-555555555555"


def body(task: str, number: int, **more: object) -> bytes:
    return json.dumps(
        {"run_id": RUN, "task_id": task, "attempt_id": f"{task}-{number}", **more}
    ).encode()


class _Raw(io.BytesIO):
    def stream(self, *args: Any, **kwargs: Any) -> Iterator[bytes]:
        yield self.read()


def answer(status: int, content: bytes = b"", **headers: str) -> AWSResponse:
    headers.setdefault("Content-Length", str(len(content)))
    return AWSResponse("http://bucket", status, headers, _Raw(content))  # type: ignore[arg-type]


def intercept(store: S3Evidence, handler: Callable[[Any], AWSResponse | None]) -> None:
    store.client.meta.events.register(
        "before-send.s3.GetObject",
        lambda request, **_: handler(request),  # type: ignore[arg-type]
    )


def test_an_object_whose_checksum_does_not_match_its_bytes_is_reported_unusable(
    evidence_s3: S3Evidence,
) -> None:
    evidence_s3.write(RUN, "api", "api-1", body("api", 1))
    evidence_s3.write(RUN, "cli", "cli-1", body("cli", 1))
    wrong = base64.b64encode(hashlib.sha256(b"other").digest()).decode()

    def handler(request: Any) -> AWSResponse | None:
        if request.url.endswith("api/api-1.json"):
            return answer(200, body("api", 1), **{"x-amz-checksum-sha256": wrong, "ETag": '"e"'})
        return None

    intercept(evidence_s3, handler)

    found = {item.where.rsplit("/", 1)[1]: item.data for item in evidence_s3.read_all(RUN)}
    assert found["api-1.json"] is None
    assert found["cli-1.json"] is not None
    with pytest.raises(StoreError, match=r"api/api-1\.json: S3 could not be read"):
        evidence_s3.read_one(RUN, "api", "api-1")


class _Spy:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.reads = 0
        self.closed = False

    def read(self, *args: Any) -> bytes:
        self.reads += 1
        data: bytes = self.inner.read(*args)
        return data

    def close(self) -> None:
        self.closed = True
        self.inner.close()


def watch(store: S3Evidence) -> list[_Spy]:
    spies: list[_Spy] = []

    def wrap(parsed: dict[str, Any], **_: Any) -> None:
        if "Body" in parsed:
            spies.append(_Spy(parsed["Body"]))
            parsed["Body"] = spies[-1]

    store.client.meta.events.register("after-call.s3.GetObject", wrap)
    return spies


def test_a_length_over_the_cap_is_answered_without_reading_the_body(
    evidence_s3: S3Evidence,
) -> None:
    key = f"runs/{RUN}/evidence/api/api-1.json"
    evidence_s3.client.put_object(
        Bucket=evidence_s3.bucket, Key=key, Body=b"x" * (MAX_EVIDENCE_BYTES + 1)
    )
    spies = watch(evidence_s3)

    stored = evidence_s3.read_one(RUN, "api", "api-1")

    assert stored is not None
    assert stored.body is None
    (spy,) = spies
    assert spy.reads == 0
    assert spy.closed


def test_the_body_is_closed_after_a_normal_read(evidence_s3: S3Evidence) -> None:
    evidence_s3.write(RUN, "api", "api-1", body("api", 1))
    spies = watch(evidence_s3)
    assert evidence_s3.read_one(RUN, "api", "api-1") is not None
    assert [spy.closed for spy in spies] == [True]


def test_more_than_a_thousand_attempts_under_one_run_are_all_read(
    evidence_s3: S3Evidence,
) -> None:
    with ThreadPoolExecutor(8) as pool:
        list(
            pool.map(
                lambda number: evidence_s3.write(RUN, "api", f"api-{number}", body("api", number)),
                range(1, 1002),
            )
        )
    found = list(evidence_s3.read_all(RUN))
    assert len(found) == 1001
    assert all(item.data is not None for item in found)


def failing(times: int | None, key_end: str) -> Callable[[Any], AWSResponse | None]:
    left = {"count": times}

    def handler(request: Any) -> AWSResponse | None:
        if not request.url.endswith(key_end):
            return None
        if left["count"] is None or left["count"] > 0:
            if left["count"] is not None:
                left["count"] -= 1
            return answer(503)
        return None

    return handler


def test_a_server_error_in_the_middle_of_a_sum_is_retried_and_the_sum_is_whole(
    evidence_s3: S3Evidence,
) -> None:
    for task in ("api", "cli", "doc"):
        evidence_s3.write(RUN, task, f"{task}-1", body(task, 1))
    intercept(evidence_s3, failing(1, "cli/cli-1.json"))
    found = list(evidence_s3.read_every())
    assert [item.data is not None for item in found] == [True, True, True]


def test_a_server_error_that_persists_reports_that_object_and_the_rest_still_count(
    evidence_s3: S3Evidence,
) -> None:
    for task in ("api", "cli", "doc"):
        evidence_s3.write(RUN, task, f"{task}-1", body(task, 1))
    intercept(evidence_s3, failing(None, "cli/cli-1.json"))
    found = {item.where.rsplit("/", 1)[1]: item.data for item in evidence_s3.read_every()}
    assert found["cli-1.json"] is None
    assert found["api-1.json"] is not None
    assert found["doc-1.json"] is not None


def test_a_bucket_that_cannot_be_listed_is_reported_unusable(evidence_s3: S3Evidence) -> None:
    gone = S3Evidence("relay-no-such-bucket", evidence_s3.client)
    (found,) = gone.read_every()
    assert found.data is None
    assert "relay-no-such-bucket" in found.where


def test_an_object_that_names_other_ids_than_its_key_is_reported_unusable(
    evidence_s3: S3Evidence,
) -> None:
    evidence_s3.write(RUN, "api", "api-1", body("api", 1))
    evidence_s3.client.put_object(
        Bucket=evidence_s3.bucket,
        Key=f"runs/{RUN}/evidence/api/api-2.json",
        Body=body("api", 3),
    )
    found = {item.where.rsplit("/", 1)[1]: item.data for item in evidence_s3.read_all(RUN)}
    assert found["api-2.json"] is None
    assert found["api-1.json"] is not None


def test_a_write_to_an_unreachable_server_ends_within_its_deadline() -> None:
    nowhere = S3Evidence("bucket", s3_server.client_for("http://127.0.0.1:1"))
    started = time.monotonic()
    with pytest.raises(StoreError):
        nowhere.write(RUN, "api", "api-1", b"{}", within=0.5)
    assert time.monotonic() - started < 2


def test_a_store_that_ignores_conditional_writes_is_refused(evidence_s3: S3Evidence) -> None:
    evidence_s3.client.meta.events.register(
        "before-parameter-build.s3.PutObject",
        lambda params, **_: params.pop("IfNoneMatch", None),
    )
    with pytest.raises(StoreError, match="does not enforce conditional writes"):
        evidence_s3.ready()
    with pytest.raises(StoreError, match="does not enforce conditional writes"):
        evidence_s3.replace(RUN, "api", "api-1", body("api", 1), None)
    assert list(evidence_s3.read_every()) == []


def test_the_conditional_write_probe_leaves_nothing_behind(evidence_s3: S3Evidence) -> None:
    evidence_s3.ready()
    evidence_s3.ready()
    listing = evidence_s3.client.list_objects_v2(Bucket=evidence_s3.bucket)
    assert listing.get("Contents", []) == []


def test_a_failure_nobody_expected_while_reading_one_object_reports_that_object(
    evidence_s3: S3Evidence,
) -> None:
    for task in ("api", "cli"):
        evidence_s3.write(RUN, task, f"{task}-1", body(task, 1))

    def explode(request: Any) -> AWSResponse | None:
        if request.url.endswith("cli/cli-1.json"):
            raise ValueError("surprise")
        return None

    intercept(evidence_s3, explode)
    found = {item.where.rsplit("/", 1)[1]: item.data for item in evidence_s3.read_all(RUN)}
    assert found["cli-1.json"] is None
    assert found["api-1.json"] is not None


def test_a_failure_nobody_expected_while_listing_reports_the_prefix(
    evidence_s3: S3Evidence,
) -> None:
    def explode(**_: Any) -> None:
        raise ValueError("surprise")

    evidence_s3.client.meta.events.register("before-send.s3.ListObjectsV2", explode)
    (found,) = evidence_s3.read_every()
    assert found.data is None
    assert evidence_s3.bucket in found.where


def test_objects_are_read_together_but_reported_in_key_order(evidence_s3: S3Evidence) -> None:
    tasks = [f"task-{number:02d}" for number in range(30)]
    for task in reversed(tasks):
        evidence_s3.write(RUN, task, f"{task}-1", body(task, 1))
    lock = threading.Lock()
    flight = {"now": 0, "peak": 0}

    def begin(**_: Any) -> None:
        with lock:
            flight["now"] += 1
            flight["peak"] = max(flight["peak"], flight["now"])
        time.sleep(0.02)

    def end(**_: Any) -> None:
        with lock:
            flight["now"] -= 1

    evidence_s3.client.meta.events.register("before-call.s3.GetObject", begin)
    evidence_s3.client.meta.events.register("after-call.s3.GetObject", end)

    found = list(evidence_s3.read_all(RUN))

    assert [item.data["task_id"] for item in found if item.data] == tasks
    assert 1 < flight["peak"] <= 16


def test_a_reader_that_stops_early_leaves_few_reads_behind(evidence_s3: S3Evidence) -> None:
    tasks = [f"task-{number:02d}" for number in range(60)]
    for task in tasks:
        evidence_s3.write(RUN, task, f"{task}-1", body(task, 1))
    reads: list[int] = []

    def read(**_: Any) -> None:
        reads.append(1)
        time.sleep(0.01)

    evidence_s3.client.meta.events.register("before-call.s3.GetObject", read)
    for _item in evidence_s3.read_all(RUN):
        break
    time.sleep(0.5)
    assert len(reads) <= 2 * 16 + 1


class _Hang(_Raw):
    def read(self, *args: Any) -> bytes:
        raise WireTimeout(None, "", "timed out")  # type: ignore[arg-type]


def hangs() -> AWSResponse:
    headers: Any = {"Content-Length": "10", "ETag": '"e"'}
    return AWSResponse("http://bucket", 200, headers, _Hang(b"x" * 10))


def fill(store: S3Evidence, count: int) -> list[str]:
    tasks = [f"task-{number:02d}" for number in range(count)]
    for task in tasks:
        store.write(RUN, task, f"{task}-1", body(task, 1))
    return tasks


def test_a_read_that_raises_and_one_that_times_out_mid_stream_are_each_reported_once(
    evidence_s3: S3Evidence,
) -> None:
    tasks = fill(evidence_s3, 40)
    lock = threading.Lock()
    gets: dict[str, int] = {}

    def handler(request: Any) -> AWSResponse | None:
        name = request.url.split("?")[0].rsplit("/", 1)[1]
        if not name.endswith(".json"):
            return None
        with lock:
            gets[name] = gets.get(name, 0) + 1
        if name == "task-05-1.json":
            raise ValueError("surprise")
        if name == "task-27-1.json":
            return hangs()
        return None

    intercept(evidence_s3, handler)
    found = list(evidence_s3.read_all(RUN))

    names = [item.where.rsplit("/", 1)[1] for item in found]
    assert names == [f"{task}-1.json" for task in tasks]
    reasons = {name: item.reason for name, item in zip(names, found, strict=True)}
    assert reasons["task-05-1.json"] == FAILED
    assert reasons["task-27-1.json"] == FAILED
    assert [name for name, reason in reasons.items() if reason is not None] == [
        "task-05-1.json",
        "task-27-1.json",
    ]
    assert all(item.data is not None for item in found if item.reason is None)
    assert gets["task-05-1.json"] == 1
    assert {
        name: count for name, count in gets.items() if name != "task-27-1.json"
    } == dict.fromkeys((name for name in names if name != "task-27-1.json"), 1)


def flying(store: S3Evidence) -> dict[str, int]:
    lock = threading.Lock()
    flight = {"now": 0, "started": 0}

    def begin(**_: Any) -> None:
        with lock:
            flight["now"] += 1
            flight["started"] += 1
        time.sleep(0.05)

    def end(**_: Any) -> None:
        with lock:
            flight["now"] -= 1

    store.client.meta.events.register("before-call.s3.GetObject", begin)
    store.client.meta.events.register("after-call.s3.GetObject", end)
    return flight


class StopReadingError(Exception):
    pass


def consume_one(store: S3Evidence) -> None:
    with reading(store.read_every()) as items:
        for _item in items:
            raise StopReadingError


def test_a_reader_that_raises_leaves_no_read_running_once_its_block_ends(
    evidence_s3: S3Evidence,
) -> None:
    fill(evidence_s3, 60)
    flight = flying(evidence_s3)

    with pytest.raises(StopReadingError):
        consume_one(evidence_s3)

    assert flight["now"] == 0
    started = flight["started"]
    time.sleep(0.4)
    assert flight["started"] == started
    assert started <= 2 * 16


def test_a_report_that_fails_on_one_object_leaves_no_read_running_when_it_raises(
    evidence_s3: S3Evidence,
) -> None:
    fill(evidence_s3, 60)
    intercept(evidence_s3, failing(None, "task-00/task-00-1.json"))
    flight = flying(evidence_s3)

    with pytest.raises(StoreError):
        evidence_data(evidence_s3, RUN)

    assert flight["now"] == 0
    started = flight["started"]
    time.sleep(0.4)
    assert flight["started"] == started
