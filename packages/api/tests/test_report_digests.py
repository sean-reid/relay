"""GET /runs/{id} and its report with and without digests: the same bytes in every state."""

import json
import random
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

import pytest
from digest_support import both, bucket_keys, s3_of
from idp_fixture import FakeIdp
from perf_seed import DAMAGED_RUNS, seed
from spend_fixture import evidence, keep

import s3_server
from api_server import call, make_app, serve
from records_fixture import make_attempt
from relay_store.backend import Backend
from relay_store.calls import watch
from relay_store.evidence import PROVISIONAL_DETAIL
from relay_store.evidence_digest import DigestedEvidence

pytestmark = pytest.mark.docker

RUNS = 4
ESCALATED = 3
Ask = Callable[..., tuple[str, str]]


@pytest.fixture
def pair(cloud: Backend, idp: FakeIdp) -> Iterator[Ask]:
    with both(cloud, idp) as ask:
        yield ask


def same(ask: Ask, run_id: str) -> dict[str, Any]:
    """The detail, the report and the markdown report agree both ways; returns the report."""
    for path, headers in (
        (f"/runs/{run_id}", {}),
        (f"/runs/{run_id}/report", {}),
        (f"/runs/{run_id}/report", {"accept": "text/markdown"}),
    ):
        full, digested = ask(path, **headers)
        assert digested == full, (path, headers)
    return json.loads(ask(f"/runs/{run_id}/report")[1])  # type: ignore[no-any-return]


def live_attempt(cloud: Backend, run_id: str, number: int, **changes: Any) -> str:
    """A new attempt of the run's first task, with its evidence."""
    task = cloud.records.tasks(run_id)[0]
    make_attempt(cloud.records, task, number)
    keep(cloud, evidence(run_id, task.task_id, number, **changes))
    return task.task_id


def test_a_run_reads_the_same_cold_and_warm(cloud: Backend, pair: Ask) -> None:
    runs = seed(cloud, RUNS)
    for run in runs:
        cold = same(pair, run)
        assert same(pair, run) == cold


def test_an_escalated_run_with_provisional_evidence_reads_the_same(
    cloud: Backend, pair: Ask
) -> None:
    run = seed(cloud, RUNS)[ESCALATED]
    report = same(pair, run)
    assert "escalation" in report
    shown = [a["evidence"] for task in report["tasks"] for a in task["attempts"] if a["evidence"]]
    assert shown


def test_a_live_run_changes_between_requests(cloud: Backend, pair: Ask) -> None:
    run = seed(cloud, RUNS)[0]
    before = same(pair, run)
    task = live_attempt(cloud, run, 9, settled="0.25", detail=PROVISIONAL_DETAIL)
    provisional = same(pair, run)
    assert provisional != before
    keep(cloud, evidence(run, task, 9, settled="0.75", held="0.10"))
    final = same(pair, run)
    assert final != provisional


def test_an_attempt_whose_evidence_is_deleted_loses_its_cells(cloud: Backend, pair: Ask) -> None:
    run = seed(cloud, RUNS)[0]
    same(pair, run)
    key = next(key for key in bucket_keys(cloud) if key.startswith(f"runs/{run}/"))
    s3_of(cloud).client.delete_object(Bucket=s3_of(cloud).bucket, Key=key)
    after = same(pair, run)
    assert any(a["evidence"] is None for task in after["tasks"] for a in task["attempts"])


def test_damaged_evidence_and_records_the_model_refuses_read_the_same(
    cloud: Backend, pair: Ask
) -> None:
    run = seed(cloud, RUNS)[DAMAGED_RUNS[0]]
    same(pair, run)
    task = cloud.records.tasks(run)[0]
    make_attempt(cloud.records, task, 7)
    bare = {"run_id": run, "task_id": task.task_id, "attempt_id": f"{task.task_id}-7", "turns": 3}
    cloud.evidence.write(run, task.task_id, f"{task.task_id}-7", json.dumps(bare).encode())
    report = same(pair, run)
    cells = [
        a["evidence"]
        for t in report["tasks"]
        for a in t["attempts"]
        if a["attempt_id"].endswith("-7")
    ]
    assert cells[0]["turns"] == 3
    assert cells[0]["model"] is None


def test_unreadable_evidence_is_a_503_both_ways(cloud: Backend, idp: FakeIdp) -> None:
    run = seed(cloud, 1)[0]
    away = s3_server.client_for(s3_server.closed_endpoint())
    shut = replace(cloud, evidence=type(s3_of(cloud))("bucket", away))
    shut = replace(shut, digested=DigestedEvidence(shut.evidence, cloud.digested.digests))  # type: ignore[arg-type, union-attr]
    with serve(make_app(shut, idp)) as url:
        for suffix in ("", "/report"):
            assert call(url, idp, "GET", f"/runs/{run}{suffix}").status_code == 503


def test_random_changes_between_requests_never_change_a_body(cloud: Backend, pair: Ask) -> None:
    runs = seed(cloud, RUNS)
    rng = random.Random(5)
    number = 20
    for step in range(25):
        run = rng.choice(runs)
        kind = rng.choice(["attempt", "settle", "provisional", "delete", "break", "nothing"])
        keys = [key for key in bucket_keys(cloud) if key.startswith(f"runs/{run}/")]
        if kind == "attempt":
            number += 1
            live_attempt(cloud, run, number, settled=f"0.{step + 1:02d}")
        elif kind in ("settle", "provisional") and keys:
            _, _, _, task, name = rng.choice(keys).split("/")
            attempt = int(name.removesuffix(".json").rsplit("-", 1)[1])
            detail = PROVISIONAL_DETAIL if kind == "provisional" else ""
            keep(cloud, evidence(run, task, attempt, settled=f"0.{step + 1:02d}", detail=detail))
        elif kind == "delete" and keys:
            s3_of(cloud).client.delete_object(Bucket=s3_of(cloud).bucket, Key=rng.choice(keys))
        elif kind == "break" and keys:
            s3_of(cloud).client.put_object(
                Bucket=s3_of(cloud).bucket, Key=rng.choice(keys), Body=b"{broken"
            )
        same(pair, run)


def request(cloud: Backend, idp: FakeIdp, path: str) -> dict[str, Any]:
    """The request log line of one warm GET of `path`."""
    lines: list[str] = []
    cloud.inputs.keep_verified(64)  # type: ignore[attr-defined]
    with serve(make_app(cloud, idp, log_line=lines.append)) as url:
        for asked in (1, 2):
            call(url, idp, "GET", path)
            deadline = time.monotonic() + 5
            while len(lines) < asked and time.monotonic() < deadline:
                time.sleep(0.005)
    return json.loads(lines[-1])  # type: ignore[no-any-return]


@pytest.mark.parametrize("suffix", ["", "/report"])
def test_a_warm_read_makes_the_same_calls_however_many_attempts_there_are(
    cloud: Backend, idp: FakeIdp, suffix: str
) -> None:
    watch(cloud.records.client, "dynamodb")  # type: ignore[attr-defined]
    run = seed(cloud, 1)[0]
    path = f"/runs/{run}{suffix}"
    few = request(cloud, idp, path)
    for number in range(10, 40):
        live_attempt(cloud, run, number, settled="0.05")
    many = request(cloud, idp, path)
    print(
        suffix or "/", few["ddb_calls"], few["s3_calls"], "->", many["ddb_calls"], many["s3_calls"]
    )
    assert many["s3_calls"] == few["s3_calls"]
    assert many["ddb_calls"] == few["ddb_calls"]
    assert few["s3_calls"] == 1
