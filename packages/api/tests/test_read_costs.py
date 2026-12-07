"""The dashboard's read routes over a seeded store: what each costs in store calls.

It prints the calls and milliseconds of each route at 30 runs and at 60, and fails if a route makes
more than a call or two per run or per attempt. With RELAY_PERF_LATENCY set the requests are
repeated with 5 ms added to every DynamoDB call and 20 ms to every S3 call, a stand-in for the
network that DynamoDB Local and the S3 server do not have.
"""

import json
import os
import statistics
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx2
import pytest
from idp_fixture import FakeIdp
from perf_seed import ATTEMPTS_PER_RUN, DAMAGED_OBJECTS, DAMAGED_RUNS, seed

from api_server import access_token, make_app, serve
from relay_api.guard import REQUEST_SECONDS
from relay_store.backend import Backend
from relay_store.calls import watch

pytestmark = pytest.mark.docker

SIZE = 30
EXTRA = DAMAGED_OBJECTS * len(DAMAGED_RUNS)
DAMAGED_OBJECTS_UNFILED = 2
REPEATS = 3
DYNAMODB_SECONDS = 0.005
S3_SECONDS = 0.020
UNBOUNDED = 600.0

Found = dict[str, tuple[str, dict[str, Any]]]


def routes(ids: list[str]) -> dict[str, str]:
    mid = ids[SIZE // 2]
    return {
        "GET /runs": "/runs",
        "GET /runs/{id}": f"/runs/{mid}",
        "GET /runs/{id}/report": f"/runs/{mid}/report",
        "GET /runs/{id}/events": f"/runs/{mid}/events",
        "GET /questions": "/questions",
        "GET /budget": "/budget",
        "GET /budget?month": "/budget?month=2026-10",
        "GET /decisions": "/decisions?limit=50",
        "GET /worker": "/worker",
        "GET /control": "/control",
    }


def fetch(api: str, idp: FakeIdp, lines: list[str], path: str) -> tuple[str, dict[str, Any]]:
    before = len(lines)
    headers = {"Authorization": f"Bearer {access_token(idp)}"}
    response = httpx2.get(api + path, headers=headers, timeout=UNBOUNDED)
    assert response.status_code == 200, (path, response.text)
    deadline = time.monotonic() + 5
    while len(lines) == before and time.monotonic() < deadline:
        time.sleep(0.005)
    return response.text, json.loads(lines[-1])


def measure(
    api: str, idp: FakeIdp, lines: list[str], paths: dict[str, str], repeats: int = REPEATS
) -> Found:
    """The median of `repeats` requests to each route, after one that warms the input cache."""
    found: Found = {}
    for label, path in paths.items():
        fetch(api, idp, lines, path)
        runs = [fetch(api, idp, lines, path) for _ in range(repeats)]
        text, line = runs[0]
        found[label] = (text, {**line, "ms": statistics.median(each[1]["ms"] for each in runs)})
    return found


@contextmanager
def slowed(cloud: Backend) -> Iterator[None]:
    clients = [
        (cloud.records.client, DYNAMODB_SECONDS),  # type: ignore[attr-defined]
        (cloud.evidence.client, S3_SECONDS),  # type: ignore[attr-defined]
    ]
    added = []
    for client, seconds in clients:

        def wait(seconds: float = seconds, **_: Any) -> None:
            time.sleep(seconds)

        client.meta.events.register("before-call.*.*", wait)
        added.append((client, wait))
    try:
        yield
    finally:
        for client, wait in added:
            client.meta.events.unregister("before-call.*.*", wait)


def cell(line: dict[str, Any]) -> str:
    over = "*" if line["ms"] > REQUEST_SECONDS * 1000 else " "
    return f"{line['ms']:7.0f}{over}"


def table(title: str, small: Found, large: Found) -> str:
    rows = [
        f"{'route':24} {'ddb':>5} {'s3':>5} {'ms':>8} | {'ddb x2':>6} {'s3 x2':>6} {'ms x2':>8}"
    ]
    for label, (_, line) in small.items():
        twice = large[label][1]
        rows.append(
            f"{label:24} {line['ddb_calls']:5} {line['s3_calls']:5} {cell(line)} | "
            f"{twice['ddb_calls']:6} {twice['s3_calls']:6} {cell(twice)}"
        )
    return f"{title} (* is past the {REQUEST_SECONDS:.0f} s request budget)\n" + "\n".join(rows)


def check_calls(runs: int, found: Found, digests: bool = True) -> None:
    """Store calls by route for a store of `runs` runs: a read per run and one per attempt at most,
    never a read per task or per run for the same data twice."""
    calls = {label: (line["ddb_calls"], line["s3_calls"]) for label, (_, line) in found.items()}
    attempts = runs * ATTEMPTS_PER_RUN
    assert calls["GET /budget"][0] <= 2 * runs + 5, calls
    assert calls["GET /budget"][1] <= attempts + EXTRA + 5, calls
    if digests:
        unfiled = DAMAGED_OBJECTS_UNFILED * len(DAMAGED_RUNS)
        assert calls["GET /budget"][1] == 1 + attempts // 1000 + unfiled, calls
    assert calls["GET /decisions"][0] <= 4 * runs + 5, calls
    assert calls["GET /decisions"][1] <= attempts + runs + EXTRA + 10, calls
    assert calls["GET /questions"][0] <= 4, calls
    assert calls["GET /runs"][0] <= 4, calls
    assert calls["GET /runs/{id}"][0] <= 30, calls
    assert calls["GET /runs/{id}"][1] <= ATTEMPTS_PER_RUN + 10, calls
    if digests:
        unfiled = DAMAGED_OBJECTS_UNFILED
        assert calls["GET /runs/{id}"][1] == 1 + unfiled, calls
        assert calls["GET /runs/{id}/report"][1] == 1 + unfiled, calls
        assert calls["GET /runs/{id}/report"][0] <= calls["GET /runs/{id}"][0] + 4, calls


def test_the_read_routes_make_few_calls_for_the_size_of_the_store(
    cloud: Backend, idp: FakeIdp
) -> None:
    watch(cloud.records.client, "dynamodb")  # type: ignore[attr-defined]
    lines: list[str] = []
    digests = os.environ.get("RELAY_PERF_DIGESTS") != "0"
    cloud.inputs.keep_verified(64 if digests else 0)  # type: ignore[attr-defined]
    app = make_app(cloud, idp, request_seconds=UNBOUNDED, log_line=lines.append, digests=digests)
    with serve(app) as api:
        paths = routes(seed(cloud, SIZE))
        small = measure(api, idp, lines, paths)
        slow = os.environ.get("RELAY_PERF_LATENCY")
        if slow:
            with slowed(cloud):
                small_slow = measure(api, idp, lines, paths, repeats=1)
        seed(cloud, SIZE, start=SIZE)
        large = measure(api, idp, lines, paths)
        if slow:
            with slowed(cloud):
                large_slow = measure(api, idp, lines, paths, repeats=1)

    print("\n" + table(f"{SIZE} runs, then {2 * SIZE}", small, large))
    if slow:
        print(table("with 5 ms per DynamoDB call and 20 ms per S3 call", small_slow, large_slow))
    check_calls(SIZE, small, digests)
    check_calls(2 * SIZE, large, digests)
