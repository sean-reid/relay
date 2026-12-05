import contextvars
import json
import threading
import time
from collections.abc import Iterator
from typing import Any, Literal

import boto3
import httpx2
import pytest
from botocore.stub import Stubber
from fastapi import FastAPI

from api_server import serve
from relay_api.timing import Timing
from relay_store.calls import watch


def client(service: Literal["dynamodb", "s3"]) -> Any:
    session = boto3.session.Session(
        aws_access_key_id="k", aws_secret_access_key="s", region_name="us-east-1"
    )
    return watch(session.client(service), service)


@pytest.fixture
def lines() -> list[str]:
    return []


@pytest.fixture
def api(lines: list[str]) -> Iterator[str]:
    table, bucket = client("dynamodb"), client("s3")
    dynamo, files = Stubber(table), Stubber(bucket)
    for _ in range(2):
        dynamo.add_response("list_tables", {"TableNames": []})
    files.add_response("list_buckets", {"Buckets": []})
    dynamo.activate()
    files.activate()
    app = FastAPI()

    @app.get("/runs/{run_id}")
    def one(run_id: str) -> dict[str, str]:
        table.list_tables()
        bucket.list_buckets()
        return {"run_id": run_id}

    @app.get("/parallel")
    def parallel() -> dict[str, str]:
        done = threading.Thread(target=contextvars.copy_context().run, args=(table.list_tables,))
        done.start()
        done.join()
        return {}

    app.add_middleware(Timing, emit=lines.append)
    with serve(app) as url:
        yield url


def last(lines: list[str]) -> dict[str, Any]:
    deadline = time.monotonic() + 2
    while not lines and time.monotonic() < deadline:
        time.sleep(0.01)
    found: dict[str, Any] = json.loads(lines[-1])
    return found


def test_a_request_is_logged_by_its_route_template_and_its_store_calls(
    api: str, lines: list[str]
) -> None:
    httpx2.get(f"{api}/runs/secret-run-id?token=abc", headers={"Authorization": "Bearer t"})
    line = last(lines)
    assert [line[key] for key in ("msg", "method", "route", "status")] == [
        "request",
        "GET",
        "/runs/{run_id}",
        200,
    ]
    assert (line["ddb_calls"], line["s3_calls"]) == (1, 1)
    assert line["ms"] >= line["ddb_ms"] >= 0
    for private in ("secret-run-id", "abc", "Bearer"):
        assert private not in lines[-1]


def test_a_path_no_route_matches_is_logged_with_no_path(api: str, lines: list[str]) -> None:
    httpx2.get(f"{api}/nothing/here?key=value")
    line = last(lines)
    assert (line["route"], line["status"]) == ("unmatched", 404)
    assert (line["ddb_calls"], line["s3_calls"]) == (0, 0)
    assert "nothing" not in lines[-1]
    assert "value" not in lines[-1]


def test_a_store_call_made_in_another_thread_is_counted(api: str, lines: list[str]) -> None:
    httpx2.get(f"{api}/parallel")
    assert last(lines)["ddb_calls"] == 1


def test_a_method_outside_the_fixed_list_is_logged_as_other(api: str, lines: list[str]) -> None:
    httpx2.request("BREW", f"{api}/runs/x")
    line = last(lines)
    assert line["method"] == "other"
    assert "BREW" not in lines[-1]


def test_a_log_write_that_fails_never_replaces_the_response() -> None:
    def broken(line: str) -> None:
        raise OSError("stdout is closed")

    app = FastAPI()

    @app.get("/ok")
    def ok() -> dict[str, str]:
        return {"fine": "yes"}

    app.add_middleware(Timing, emit=broken)
    with serve(app) as url:
        answer = httpx2.get(f"{url}/ok")
    assert (answer.status_code, answer.json()) == (200, {"fine": "yes"})
