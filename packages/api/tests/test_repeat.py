from dataclasses import replace

import pytest
from idp_fixture import FakeIdp

from api_server import make_app, queue, serve, upload
from bundle_fixture import Bundle
from relay_domain.bundle import BundleIndex
from relay_store.backend import Backend
from relay_store.errors import StoreUnavailableError
from relay_store.s3 import S3Inputs
from relay_store.s3_uploads import Kept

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
        def accept(
            self, upload_id: str, keep: bool = False, declared: BundleIndex | None = None
        ) -> Kept:
            kept = super().accept(upload_id, keep, declared)
            if failures:
                failures.pop()
                raise StoreUnavailableError("the store went away")
            return kept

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
