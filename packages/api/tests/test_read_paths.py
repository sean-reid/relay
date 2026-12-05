"""The dashboard's read routes over a seeded store: what each costs in store calls, and that its
response does not change.

The golden file holds a digest of each response with ids named by position. With
RELAY_PERF_RECORD set the file is rewritten from the answers, and with RELAY_PERF_DUMP set to a
directory the normalised responses are written there to diff. With RELAY_PERF_LATENCY set the
requests are repeated with 5 ms added to every DynamoDB call and 20 ms to every S3 call, a stand-in
for the network that DynamoDB Local and the S3 server do not have.
"""

import hashlib
import json
import os
import statistics
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from idp_fixture import FakeIdp
from perf_seed import ATTEMPTS_PER_RUN, normalised, seed

from api_server import access_token, make_app, serve
from relay_api.guard import REQUEST_SECONDS
from relay_store.backend import Backend
from relay_store.calls import watch

pytestmark = pytest.mark.docker

SIZE = 30
GOLDEN = Path(__file__).parent / "golden_reads.json"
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


def check_calls(runs: int, found: Found) -> None:
    """Store calls by route for a store of `runs` runs: a read per run and one per attempt at most,
    never a read per task or per run for the same data twice."""
    calls = {label: (line["ddb_calls"], line["s3_calls"]) for label, (_, line) in found.items()}
    attempts = runs * ATTEMPTS_PER_RUN
    assert calls["GET /budget"][0] <= 2 * runs + 5, calls
    assert calls["GET /budget"][1] <= attempts + 5, calls
    assert calls["GET /decisions"][0] <= 4 * runs + 5, calls
    assert calls["GET /decisions"][1] <= attempts + runs + 10, calls
    assert calls["GET /questions"][0] <= 4, calls
    assert calls["GET /runs"][0] <= 4, calls
    assert calls["GET /runs/{id}"][0] <= 30, calls
    assert calls["GET /runs/{id}"][1] <= ATTEMPTS_PER_RUN + 10, calls


def digest(text: str) -> str:
    return hashlib.sha256(normalised(text).encode()).hexdigest()


def test_the_read_routes_answer_as_recorded_and_their_calls_are_counted(
    cloud: Backend, idp: FakeIdp
) -> None:
    watch(cloud.records.client, "dynamodb")  # type: ignore[attr-defined]
    lines: list[str] = []
    with serve(make_app(cloud, idp, request_seconds=UNBOUNDED, log_line=lines.append)) as api:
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
    dump = os.environ.get("RELAY_PERF_DUMP")
    if dump:
        for label, (text, _) in small.items():
            name = label.replace(" ", "_").replace("/", "-").replace("?", "-")
            (Path(dump) / f"{name}.json").write_text(normalised(text))
    found = {label: digest(text) for label, (text, _) in small.items()}
    if os.environ.get("RELAY_PERF_RECORD"):
        GOLDEN.write_text(json.dumps(found, indent=2) + "\n")
    assert found == json.loads(GOLDEN.read_text())
    check_calls(SIZE, small)
    check_calls(2 * SIZE, large)
