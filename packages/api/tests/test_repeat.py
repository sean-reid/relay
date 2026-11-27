import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from idp_fixture import FakeIdp

from api_server import call, make_app, queue, serve, upload
from bundle_fixture import Bundle
from relay_api.auth import from_gateway
from relay_api.config import build_app
from relay_domain.bundle import BundleFile, BundleIndex, content_hash
from relay_domain.manifest import RunManifest
from relay_store.backend import Backend
from relay_store.errors import StoreUnavailableError
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker


def test_a_repeat_with_the_same_upload_after_completion_answers_200_with_the_first_run(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    upload_id = upload(api, idp, bundle)
    sha = bundle.index().content_sha256
    first = queue(api, idp, "once", upload_id=upload_id, content_sha256=sha)
    assert first.status_code == 201
    again = queue(api, idp, "once", upload_id=upload_id, content_sha256=sha)
    assert again.status_code == 200
    assert again.json() == {"run": first.json()["run"], "created": False}


def test_an_unknown_upload_under_an_unused_key_is_still_a_404(api: str, idp: FakeIdp) -> None:
    response = queue(api, idp, "unused", upload_id="0" * 32, content_sha256="1" * 64)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_upload"


def test_a_submit_retried_after_a_failure_between_finalize_and_submit_queues_one_run(
    cloud: Backend, idp: FakeIdp, bundle: Bundle
) -> None:
    assert isinstance(cloud.inputs, S3Inputs)
    inputs = cloud.inputs
    failures = [1]

    class Failing(S3Inputs):
        def manifest(self, content_sha256: str) -> RunManifest:
            if failures:
                failures.pop()
                raise StoreUnavailableError("the store went away")
            return super().manifest(content_sha256)

    flaky = Failing(inputs.bucket, inputs.client, inputs.cache)
    with serve(make_app(replace(cloud, inputs=flaky), idp)) as url:
        upload_id = upload(url, idp, bundle)
        both = {"upload_id": upload_id, "content_sha256": bundle.index().content_sha256}
        first = queue(url, idp, "retried", **both)
        assert first.status_code == 503
        second = queue(url, idp, "retried", **both)
        assert second.status_code == 201
        third = queue(url, idp, "retried", **both)
        assert third.status_code == 200
    assert third.json()["run"] == second.json()["run"]
    assert len(cloud.records.runs().runs) == 1


def declared(count: int) -> dict[str, Any]:
    files = tuple(
        BundleFile(path=f"attachments/f{number:05d}.txt", sha256=f"{number:064x}", size=7)
        for number in range(count)
    )
    index = BundleIndex(
        schema_version="1.0",
        manifest_sha256="0" * 64,
        content_sha256=content_hash(files),
        files=files,
    )
    return index.model_dump(mode="json")


def test_two_thousand_declared_files_get_urls_within_a_few_seconds(api: str, idp: FakeIdp) -> None:
    index = declared(2000)
    started = time.monotonic()
    response = call(api, idp, "POST", "/uploads", json={"index": index})
    elapsed = time.monotonic() - started
    assert response.status_code == 201
    assert len(response.json()["files"]) == 2000
    assert elapsed < 5
    assert len(response.content) < 6_000_000
    assert len(response.content) / 2000 < 1200


def test_a_bundle_declaring_more_than_the_cap_is_too_large(api: str, idp: FakeIdp) -> None:
    response = call(api, idp, "POST", "/uploads", json={"index": declared(5001)})
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "too_large"
    paths = [f"attachments/f{number}.txt" for number in range(5001)]
    opened = call(api, idp, "POST", "/uploads", json={"index": declared(3)}).json()
    urls = call(api, idp, "POST", f"/uploads/{opened['upload_id']}/urls", json={"paths": paths})
    assert urls.status_code == 413
    assert urls.json()["error"]["code"] == "too_large"


def test_the_lambda_stores_have_a_deadline_inside_the_function_timeout(
    cloud: Backend,
    table: str,
    s3: S3Inputs,
    evidence_bucket: str,
    dynamodb_endpoint: str,
    s3_endpoint: str,
    tmp_path: Path,
) -> None:
    environ = {
        "RELAY_TABLE_NAME": table,
        "RELAY_INPUTS_BUCKET": s3.bucket,
        "RELAY_EVIDENCE_BUCKET": evidence_bucket,
        "RELAY_WORK": str(tmp_path / "work"),
        "RELAY_AWS_ENDPOINT_DYNAMODB": dynamodb_endpoint,
        "RELAY_AWS_ENDPOINT_S3": s3_endpoint,
    }
    services = build_app(from_gateway, environ).state.services
    assert services.inputs.deadline < 29
    assert services.records.deadline_seconds < 29
