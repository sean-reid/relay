import socket
import time
from pathlib import Path
from typing import Any

import pytest
from idp_fixture import FakeIdp

from api_server import access_token, make_app, serve
from bundle_fixture import Bundle
from relay_auth.netio import Reply
from relay_cli.remote import ApiClient, RemoteError, wait_seconds
from relay_cli.remote_submit import put_file
from relay_domain.bundle import BundleFile
from relay_store.backend import Backend
from relay_store.s3 import S3Inputs


def reply(**headers: str) -> Reply:
    return Reply(503, headers, b"")


def test_retry_after_is_honoured_within_bounds() -> None:
    assert wait_seconds(reply(**{"retry-after": "7"})) == 7
    assert wait_seconds(reply(**{"retry-after": "100000"})) == 30
    assert wait_seconds(reply(**{"retry-after": "-4"})) == 0
    assert wait_seconds(reply(**{"retry-after": "tomorrow"})) == 2
    assert wait_seconds(reply()) == 2


@pytest.mark.docker
def test_a_503_is_retried_after_the_wait_it_asks_for_and_then_surfaces(
    cloud: Backend, idp: FakeIdp, tmp_path: Path
) -> None:
    assert isinstance(cloud.inputs, S3Inputs)
    away = S3Inputs("relay-no-such-bucket-0", cloud.inputs.client, tmp_path / "cache")
    waits: list[float] = []
    with serve(make_app(Backend(cloud.records, away, cloud.scratch), idp)) as url:
        client = ApiClient(url, lambda: access_token(idp), sleep=waits.append)
        index = Bundle().index().model_dump(mode="json")
        with pytest.raises(RemoteError) as caught:
            client.call("POST", "/uploads", body={"index": index})
    assert waits == [5, 5, 5]
    assert (caught.value.status, caught.value.code) == (503, "store_unavailable")


@pytest.mark.docker
def test_an_expired_upload_url_is_replaced_once_and_the_put_succeeds(
    api: str, idp: FakeIdp, cloud: Backend, tmp_path: Path
) -> None:
    assert isinstance(cloud.inputs, S3Inputs)
    bundle = Bundle()
    directory = tmp_path / "bundle"
    (directory / "attachments").mkdir(parents=True)
    for path, data in bundle.files.items():
        (directory / path).write_bytes(data)
    client = ApiClient(api, lambda: access_token(idp))
    opened = client.json("POST", "/uploads", body={"index": bundle.index().model_dump(mode="json")})
    entry = next(item for item in bundle.index().files if item.path == "brief.md")
    stale = cloud.inputs.presign_put(opened["upload_id"], "brief.md", 1)
    time.sleep(2.5)
    signed: dict[str, Any] = {"url": stale.url, "headers": stale.headers}
    waits: list[float] = []
    problem = put_file(client, directory, opened["upload_id"], entry, signed, waits.append)
    assert problem is None
    keys = cloud.inputs.client.list_objects_v2(Bucket=cloud.inputs.bucket, Prefix="uploads/")
    assert any(item["Key"].endswith("files/brief.md") for item in keys["Contents"])


def test_a_put_is_tried_three_times_and_the_message_does_not_carry_the_url(
    idp: FakeIdp, tmp_path: Path
) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (tmp_path / "a.txt").write_bytes(b"abc")
    entry = BundleFile(path="a.txt", sha256="0" * 64, size=3)
    signed = {
        "url": f"http://127.0.0.1:{port}/secret-bucket/key?X-Amz-Signature=abc",
        "headers": {},
    }
    waits: list[float] = []
    client = ApiClient("http://127.0.0.1:1", lambda: "unused")
    problem = put_file(client, tmp_path, "0" * 32, entry, signed, waits.append)
    assert problem == "a.txt could not be uploaded"
    assert len(waits) == 2
