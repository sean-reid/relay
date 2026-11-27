import logging
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI
from idp_fixture import FakeIdp

from api_server import call, make_app, queue, queue_upload, serve, unreachable_inputs
from bundle_fixture import Bundle
from relay_domain.bundle import BundleFile, BundleIndex, content_hash
from relay_domain.events import StaleVersionError
from relay_store.backend import Backend
from relay_store.presign import MAX_PUT_BYTES
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker


def ours(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.name == "relay_api")


def failure(response: httpx2.Response, status: int, code: str) -> dict[str, object]:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str)
    return dict(body["error"])


def test_malformed_request_is_400(api: str, idp: FakeIdp) -> None:
    both = call(
        api,
        idp,
        "POST",
        "/runs",
        json={"upload_id": "0" * 32},
        headers={"Idempotency-Key": "k"},
    )
    assert "problems" not in failure(both, 400, "malformed_request")
    bad_key = call(
        api,
        idp,
        "POST",
        "/runs",
        json={"content_sha256": "0" * 64},
        headers={"Idempotency-Key": "a b"},
    )
    failure(bad_key, 400, "malformed_request")
    failure(call(api, idp, "GET", "/runs", params={"limit": 500}), 400, "malformed_request")
    failure(call(api, idp, "GET", "/runs", params={"before": "forged"}), 400, "malformed_request")


def test_unknown_run_is_404(api: str, idp: FakeIdp) -> None:
    failure(call(api, idp, "GET", "/runs/" + "0" * 12), 404, "unknown_run")
    failure(call(api, idp, "GET", "/runs/not a run/events"), 404, "unknown_run")


def test_unknown_upload_is_404(api: str, idp: FakeIdp) -> None:
    response = queue(api, idp, "k", upload_id="0" * 32, content_sha256="1" * 64)
    failure(response, 404, "unknown_upload")
    kept = queue(api, idp, "k", content_sha256="0" * 64)
    failure(kept, 404, "unknown_upload")
    urls = call(api, idp, "POST", "/uploads/" + "0" * 32 + "/urls", json={"paths": ["a"]})
    failure(urls, 404, "unknown_upload")


def test_idempotency_conflict_is_409(api: str, idp: FakeIdp, bundle: Bundle) -> None:
    assert queue_upload(api, idp, "same", bundle).status_code == 201
    other = Bundle()
    other.files["brief.md"] = b"changed\n"
    response = queue_upload(api, idp, "same", other)
    failure(response, 409, "idempotency_conflict")


def test_stale_version_is_409(cloud: Backend, idp: FakeIdp) -> None:
    app = make_app(cloud, idp)

    @app.get("/moved")
    def moved() -> None:
        raise StaleVersionError(1, 2)

    with serve(app) as url:
        failure(call(url, idp, "GET", "/moved"), 409, "stale_version")


def test_a_file_over_five_gibibytes_is_413(api: str, idp: FakeIdp, bundle: Bundle) -> None:
    index = bundle.index()
    big = BundleFile(path="brief.md", sha256=index.files[0].sha256, size=MAX_PUT_BYTES + 1)
    declared = BundleIndex(
        schema_version="1.0",
        manifest_sha256=index.manifest_sha256,
        content_sha256=content_hash((big,)),
        files=(big,),
    )
    response = call(api, idp, "POST", "/uploads", json={"index": declared.model_dump(mode="json")})
    failure(response, 413, "too_large")


def test_a_body_over_five_mebibytes_is_413(api: str, idp: FakeIdp) -> None:
    response = call(api, idp, "POST", "/uploads", content=b"x" * (5 << 20 | 1))
    failure(response, 413, "too_large")


def test_upload_rejected_is_422_with_problems(api: str, idp: FakeIdp, bundle: Bundle) -> None:
    opened = call(
        api, idp, "POST", "/uploads", json={"index": bundle.index().model_dump(mode="json")}
    ).json()
    sent = next(item for item in opened["files"] if item["path"] == "brief.md")
    put = httpx2.put(sent["url"], content=bundle.files["brief.md"], headers=sent["headers"])
    assert put.status_code == 200
    rejected = queue(
        api, idp, "k", upload_id=opened["upload_id"], content_sha256=bundle.index().content_sha256
    )
    error = failure(rejected, 422, "upload_rejected")
    problems = error["problems"]
    assert isinstance(problems, list)
    assert "run.yaml was not uploaded" in problems
    assert "brief.md was not uploaded" not in problems


def test_store_unavailable_is_503_and_names_nothing(
    cloud: Backend,
    idp: FakeIdp,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    away = unreachable_inputs(tmp_path / "cache")
    app = make_app(replace(cloud, inputs=away), idp)
    caplog.set_level(logging.DEBUG, logger="relay_api")
    with serve(app) as url:
        index = Bundle().index().model_dump(mode="json")
        response = call(url, idp, "POST", "/uploads", json={"index": index})
    error = failure(response, 503, "store_unavailable")
    assert response.headers["retry-after"] == "5"
    assert "problems" not in error
    assert "127.0.0.1" not in response.text + ours(caplog)


def test_a_store_refusal_that_is_not_an_outage_is_a_500_that_names_only_its_class(
    cloud: Backend,
    idp: FakeIdp,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    inputs = cloud.inputs
    assert isinstance(inputs, S3Inputs)
    missing = S3Inputs("relay-no-such-bucket-0", inputs.client, tmp_path / "cache")
    app = make_app(replace(cloud, inputs=missing), idp)
    caplog.set_level(logging.DEBUG, logger="relay_api")
    with serve(app) as url:
        index = Bundle().index().model_dump(mode="json")
        response = call(url, idp, "POST", "/uploads", json={"index": index})
    failure(response, 500, "internal_error")
    assert "retry-after" not in response.headers
    assert "relay-no-such-bucket-0" not in response.text + ours(caplog)
    assert "store failure: StoreError" in ours(caplog)


def test_an_unexpected_failure_is_a_500_that_leaks_nothing(
    cloud: Backend, idp: FakeIdp, caplog: pytest.LogCaptureFixture
) -> None:
    app: FastAPI = make_app(cloud, idp)

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("secret-table-name")

    caplog.set_level(logging.DEBUG, logger="relay_api")
    with serve(app) as url:
        response = call(url, idp, "GET", "/boom")
    failure(response, 500, "internal_error")
    assert "secret-table-name" not in response.text + ours(caplog)
    assert "RuntimeError" in ours(caplog)


def test_an_unknown_route_is_a_404_envelope(api: str, idp: FakeIdp) -> None:
    failure(call(api, idp, "GET", "/nowhere"), 404, "not_found")
    failure(call(api, idp, "PUT", "/health"), 405, "method_not_allowed")
