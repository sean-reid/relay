import json
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from idp_fixture import FakeIdp

import s3_server
from api_server import call, make_app, queue_upload, serve
from bundle_fixture import Bundle
from records_fixture import make_attempt, make_task
from relay_store.backend import Backend
from relay_store.errors import StoreUnavailableError
from relay_store.evidence_s3 import S3Evidence
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker

BUDGET_SECONDS = 2.0
STALL_READ_SECONDS = 2
BOUND_SECONDS = 8.0


@contextmanager
def silent_server() -> Iterator[str]:
    """A loopback port that accepts connections and never answers."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"


def queued_run(api: str, idp: FakeIdp, bundle: Bundle) -> str:
    return str(queue_upload(api, idp, "budget", bundle).json()["run"]["run_id"])


def stalled_store(url: str, tmp_path: Path) -> S3Inputs:
    client = s3_server.client_for(url, read_timeout=STALL_READ_SECONDS)
    return S3Inputs("bucket", client, tmp_path / "cache")


def test_the_bound_is_much_tighter_than_an_unbudgeted_stall(bundle: Bundle, tmp_path: Path) -> None:
    with silent_server() as stalled:
        inputs = stalled_store(stalled, tmp_path)
        started = time.monotonic()
        with pytest.raises(StoreUnavailableError):
            inputs.manifest("0" * 64)
        unbudgeted = time.monotonic() - started
    assert unbudgeted >= 2 * BOUND_SECONDS, f"{unbudgeted:.1f} s"


@pytest.mark.parametrize("suffix", ["", "/report"])
def test_a_stalled_store_ends_a_request_as_503_inside_the_budget(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, tmp_path: Path, suffix: str
) -> None:
    run_id = queued_run(api, idp, bundle)
    with silent_server() as stalled:
        app = make_app(
            replace(cloud, inputs=stalled_store(stalled, tmp_path)),
            idp,
            request_seconds=BUDGET_SECONDS,
        )
        with serve(app) as url:
            started = time.monotonic()
            response = call(url, idp, "GET", f"/runs/{run_id}{suffix}")
            elapsed = time.monotonic() - started
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "store_unavailable"
    assert response.headers["retry-after"] == "5"
    assert elapsed < BOUND_SECONDS, f"{elapsed:.1f} s"


def evidence_for(api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend) -> tuple[str, str, str]:
    run_id = queued_run(api, idp, bundle)
    task = make_task(cloud.records, run_id)
    attempt = make_attempt(cloud.records, task, 1)
    return run_id, task.task_id, attempt.attempt_id


def test_evidence_that_cannot_be_read_right_now_makes_detail_and_report_a_503(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id, _, _ = evidence_for(api, idp, bundle, cloud)
    away = S3Evidence("bucket", s3_server.client_for(s3_server.closed_endpoint()))
    with serve(make_app(replace(cloud, evidence=away), idp)) as url:
        for suffix in ("", "/report"):
            response = call(url, idp, "GET", f"/runs/{run_id}{suffix}")
            assert response.status_code == 503, suffix
            assert response.headers["retry-after"] == "5"


def test_damaged_evidence_is_still_a_200_with_that_attempts_spend_empty(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id, task_id, attempt_id = evidence_for(api, idp, bundle, cloud)
    cloud.evidence.write(run_id, task_id, attempt_id, b"not json at all")
    detail = call(api, idp, "GET", f"/runs/{run_id}")
    assert detail.status_code == 200
    held = next(item for item in detail.json()["tasks"] if item["id"] == task_id)
    assert held["attempts"][0]["evidence"] is None
    good = {
        "run_id": run_id,
        "task_id": task_id,
        "attempt_id": attempt_id,
        "ledger_usd": "0.500000",
    }
    cloud.evidence.write(run_id, task_id, attempt_id, json.dumps(good).encode())
    again = call(api, idp, "GET", f"/runs/{run_id}/report").json()
    reported = next(item for item in again["tasks"] if item["id"] == task_id)
    assert reported["attempts"][0]["evidence"]["ledger_usd"] == "0.500000"


def test_evidence_the_store_refuses_to_read_is_a_500_and_not_a_200_with_spend_missing(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id, _, _ = evidence_for(api, idp, bundle, cloud)
    assert isinstance(cloud.evidence, S3Evidence)
    denied = S3Evidence(cloud.evidence.bucket, cloud.evidence.client)

    def deny(params: dict[str, Any], **_: object) -> Any:
        error = {"Error": {"Code": "AccessDenied", "Message": "no"}}
        meta = {"ResponseMetadata": {"HTTPStatusCode": 403}}
        return SimpleNamespace(status_code=403, headers={}), error | meta

    denied.client.meta.events.register("before-call.s3.ListObjectsV2", deny)
    with serve(make_app(replace(cloud, evidence=denied), idp)) as url:
        for suffix in ("", "/report"):
            response = call(url, idp, "GET", f"/runs/{run_id}{suffix}")
            assert response.status_code == 500, suffix
            assert response.json()["error"]["code"] == "internal_error"
            assert "retry-after" not in response.headers
