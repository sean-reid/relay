import _thread
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from idp_fixture import FakeIdp

import relay_cli.remote_submit as remote_submit
from api_server import access_token
from relay_auth.netio import Reply
from relay_auth.netio import send as real_send
from relay_cli.prepare import prepare
from relay_cli.remote import ApiClient
from relay_domain.bundle import BundleFile
from relay_store.backend import Backend
from relay_store.s3 import S3Inputs
from repo_fixture import Repo

pytestmark = pytest.mark.docker

FILES = 40


def test_an_interrupt_after_the_first_put_stops_the_queue_and_deletes_the_upload(
    api: str,
    idp: FakeIdp,
    repo: Repo,
    handoff: Path,
    cloud: Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (handoff / "attachments").mkdir()
    for number in range(FILES):
        (handoff / "attachments" / f"f{number:02d}.txt").write_text(f"file {number}\n")
    assert prepare(handoff, repo.root).ready
    puts: list[str] = []
    first_done = threading.Event()

    def interrupting(method: str, url: str, **options: Any) -> Reply:
        if method == "PUT":
            puts.append(url)
            time.sleep(0.05)
        reply = real_send(method, url, **options)
        if method == "PUT" and not first_done.is_set():
            first_done.set()
            _thread.interrupt_main()
        return reply

    monkeypatch.setattr(remote_submit, "send", interrupting)
    client = ApiClient(api, lambda: access_token(idp))
    with pytest.raises(KeyboardInterrupt):
        remote_submit.submit(client, handoff)

    assert 1 <= len(puts) < FILES
    assert cloud.records.runs().runs == ()
    assert isinstance(cloud.inputs, S3Inputs)
    listing = cloud.inputs.client.list_objects_v2(Bucket=cloud.inputs.bucket, Prefix="uploads/")
    assert listing.get("Contents", []) == []


def test_a_put_that_is_told_to_stop_sends_nothing_and_does_not_wait(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"abc")
    entry = BundleFile(path="a.txt", sha256="0" * 64, size=3)
    signed = {"url": "http://127.0.0.1:1/never", "headers": {}}
    waits: list[float] = []
    stop = threading.Event()
    stop.set()
    client = ApiClient("http://127.0.0.1:1", lambda: "unused")
    problem = remote_submit.put_file(client, tmp_path, "0" * 32, entry, signed, waits.append, stop)
    assert problem == "a.txt was not uploaded"
    assert waits == []
