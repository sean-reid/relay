"""What a submit asks S3 for, counted at the client, and what the request log says it cost."""

import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber
from idp_fixture import FakeIdp

from api_server import make_app, queue, serve, upload
from bundle_fixture import Bundle
from fake_jev import FakeJev
from relay_api.advice import Advisor, KeySource
from relay_store.backend import Backend
from relay_store.s3 import S3Inputs

pytestmark = pytest.mark.docker

PARAMETER = "/relay/secrets/typesafe-api-key"
KEY = "tsk-live-0123456789-SECRET"
FILES = 60


class Requests:
    def __init__(self, inputs: S3Inputs) -> None:
        self.calls: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        inputs.client.meta.events.register("before-call.s3.*", self._note)

    def _note(self, model: Any, params: dict[str, Any], **_: object) -> None:
        with self._lock:
            self.calls.append((model.name, params["url"]))

    def count(self, operation: str, part: str) -> int:
        return sum(1 for name, url in self.calls if name == operation and part in url)

    def clear(self) -> None:
        self.calls.clear()


def wide(count: int = FILES) -> Bundle:
    bundle = Bundle()
    number = 0
    while len(bundle.files) < count:
        bundle.files[f"attachments/f{number:04d}.dat"] = f"file {number}\n".encode() * 40
        number += 1
    return bundle


@pytest.fixture
def lines() -> list[str]:
    return []


@pytest.fixture
def jev() -> Iterator[FakeJev]:
    fake = FakeJev()
    fake.start()
    yield fake
    fake.stop()


def stubbed_key() -> Any:
    client = boto3.client(
        "ssm", region_name="us-east-1", aws_access_key_id="id", aws_secret_access_key="secret"
    )
    stubber = Stubber(client)
    stubber.add_response(
        "get_parameter",
        {"Parameter": {"Value": KEY}},
        {"Name": PARAMETER, "WithDecryption": True},
    )
    stubber.activate()
    return client


@pytest.fixture
def served(
    cloud: Backend, idp: FakeIdp, jev: FakeJev, lines: list[str]
) -> Iterator[tuple[str, Requests]]:
    assert isinstance(cloud.inputs, S3Inputs)
    advisor = Advisor(
        frozenset({"owner/repo"}), KeySource(PARAMETER, stubbed_key()), base_url=jev.url
    )
    with serve(make_app(cloud, idp, log_line=lines.append, advisor=advisor)) as url:
        yield url, Requests(cloud.inputs)


def request_log(lines: list[str]) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while not any('"route":"/runs"' in line for line in lines) and time.monotonic() < deadline:
        time.sleep(0.02)
    posted: list[dict[str, Any]] = [json.loads(line) for line in lines if '"route":"/runs"' in line]
    assert len(posted) == 1
    return posted[0]


def test_a_submit_reads_the_upload_index_once_and_the_kept_inputs_not_at_all(
    served: tuple[str, Requests], idp: FakeIdp, cloud: Backend, lines: list[str]
) -> None:
    api, requests = served
    bundle = wide()
    upload_id = upload(api, idp, bundle)
    sha = bundle.index().content_sha256
    lines.clear()
    requests.clear()
    response = queue(api, idp, "k", upload_id=upload_id, content_sha256=sha)
    assert response.status_code == 201, response.text
    assert cloud.records.advice(response.json()["run"]["run_id"]).reason is None  # type: ignore[union-attr]
    assert requests.count("GetObject", f"/uploads/{upload_id}/bundle.json") == 1
    assert requests.count("GetObject", f"/inputs/{sha}/manifest.json") == 0
    assert requests.count("GetObject", f"/inputs/{sha}/files/") == 0
    assert requests.count("GetObject", f"/inputs/{sha}/bundle.json") == 1
    assert requests.count("GetObject", "/files/") == len(bundle.files)


def test_the_request_log_counts_every_s3_call_including_the_ones_on_pool_threads(
    served: tuple[str, Requests], idp: FakeIdp, lines: list[str]
) -> None:
    api, requests = served
    bundle = wide()
    upload_id = upload(api, idp, bundle)
    lines.clear()
    requests.clear()
    response = queue(
        api, idp, "k", upload_id=upload_id, content_sha256=bundle.index().content_sha256
    )
    assert response.status_code == 201, response.text
    logged = request_log(lines)
    assert logged["s3_calls"] == len(requests.calls)
    assert logged["s3_calls"] > 2 * len(bundle.files)
    assert logged["s3_ms"] > 0


def test_a_repeat_by_content_hash_reads_the_index_and_manifest_once_each(
    served: tuple[str, Requests], idp: FakeIdp, cloud: Backend
) -> None:
    api, requests = served
    bundle = wide(10)
    sha = cloud.inputs.finalize(bundle_upload(cloud, bundle)).content_sha256
    requests.clear()
    response = queue(api, idp, "k", content_sha256=sha)
    assert response.status_code == 201, response.text
    assert requests.count("GetObject", f"/inputs/{sha}/bundle.json") == 1
    assert requests.count("GetObject", f"/inputs/{sha}/manifest.json") == 1
    assert requests.count("GetObject", f"/inputs/{sha}/files/brief.md") == 1
    assert cloud.records.advice(response.json()["run"]["run_id"]).reason is None  # type: ignore[union-attr]


def bundle_upload(cloud: Backend, bundle: Bundle) -> str:
    assert isinstance(cloud.inputs, S3Inputs)
    return bundle.upload(cloud.inputs)


def test_the_run_is_the_same_whichever_way_the_inputs_were_read(
    served: tuple[str, Requests], idp: FakeIdp
) -> None:
    api, _ = served
    bundle = wide(10)
    sha = bundle.index().content_sha256
    fresh = queue(api, idp, "one", upload_id=upload(api, idp, bundle), content_sha256=sha)
    again = queue(api, idp, "two", content_sha256=sha)
    assert (fresh.status_code, again.status_code) == (201, 201)
    first, second = fresh.json()["run"], again.json()["run"]
    differing = {name for name in first if first[name] != second[name]}
    assert differing <= {
        "run_id",
        "created_at",
        "updated_at",
        "submitted_at",
        "deadline_at",
        "idempotency_key",
    }
