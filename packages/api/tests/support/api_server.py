"""The real API under uvicorn on a free loopback port, over real stores, for any package's tests."""

import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2
import uvicorn
from fastapi import FastAPI
from idp_fixture import CLIENT_ID, SUB, FakeIdp, sign

import s3_server
from bundle_fixture import Bundle
from relay_api.advice import Advisor
from relay_api.app import create_app
from relay_api.bearer import BearerAuth
from relay_api.deps import no_key
from relay_api.guard import REQUEST_SECONDS
from relay_api.nudge import Nudge, nothing
from relay_api.pass_chance import PassChance
from relay_store.backend import Backend
from relay_store.s3 import S3Inputs

RESOURCE = "relay-api"
BOTH = f"openid email {RESOURCE}/runs:read {RESOURCE}/runs:write"
READ_ONLY = f"openid email {RESOURCE}/runs:read"
WRITE_ONLY = f"openid email {RESOURCE}/runs:write"


def fixtures_listed() -> frozenset[str]:
    """The list of a token function that may publish for the repository the handoffs name."""
    return frozenset({"OWNER/REPO"})


def silent(line: str) -> None:
    """The request log, dropped: an app in the test's process would write into the stdout the
    command under test is being read from."""


def make_app(
    cloud: Backend,
    idp: FakeIdp,
    client_ids: tuple[str, ...] = (CLIENT_ID,),
    request_seconds: float = REQUEST_SECONDS,
    month_limit_usd: str | None = None,
    nudge: Nudge = nothing,
    log_line: Callable[[str], None] = silent,
    digests: bool = True,
    advisor: Advisor | None = None,
    answer_key: Callable[[], str | None] = no_key,
    pass_chance: PassChance | None = None,
    repositories: Callable[[], frozenset[str] | None] | None = fixtures_listed,
) -> FastAPI:
    """The app over `cloud`. With `digests` it reads evidence through the digests, unless the
    caller swapped the evidence store for another."""
    held = cloud.digested
    digested = held if digests and held and held.evidence is cloud.evidence else None
    auth = BearerAuth(idp.issuer, client_ids, RESOURCE, clock=lambda: idp.clock.seconds)
    return create_app(
        cloud.records,
        cloud.inputs,
        cloud.evidence,
        cloud.control,
        cloud.lifecycle,
        cloud.notes,
        auth,
        "test",
        request_seconds=request_seconds,
        month_limit_usd=month_limit_usd,
        nudge=nudge,
        advisor=advisor,
        pass_chance=pass_chance,
        log_line=log_line,
        digested=digested,
        answer_key=answer_key,
        bundles=cloud.bundles,
        repositories=repositories,
    )


@contextmanager
def serve(app: FastAPI) -> Iterator[str]:
    """Run `app` under uvicorn and yield its base URL."""
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("the API did not start")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(10)


@contextmanager
def silent_server() -> Iterator[str]:
    """A loopback port that accepts connections and never answers."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"


def access_token(idp: FakeIdp, scope: str = BOTH, client_id: str = CLIENT_ID, **claims: Any) -> str:
    """A signed access token as the identity provider would issue it now."""
    now = int(idp.clock.seconds)
    body = {
        "iss": idp.issuer,
        "sub": SUB,
        "iat": now,
        "exp": now + 3600,
        "token_use": "access",
        "client_id": client_id,
        "scope": scope,
        **claims,
    }
    return sign(body)


def call(
    api: str, idp: FakeIdp, method: str, path: str, *, token: str | None = None, **options: Any
) -> httpx2.Response:
    headers = {
        "Authorization": f"Bearer {token or access_token(idp)}",
        **options.pop("headers", {}),
    }
    return httpx2.request(method, api + path, headers=headers, timeout=20, **options)


def upload(api: str, idp: FakeIdp, bundle: Bundle) -> str:
    opened = call(
        api, idp, "POST", "/uploads", json={"index": bundle.index().model_dump(mode="json")}
    )
    assert opened.status_code == 201, opened.text
    body = opened.json()
    assert [item["path"] for item in body["files"]] == sorted(bundle.files)
    for item in body["files"]:
        sent = httpx2.put(
            item["url"], content=bundle.files[item["path"]], headers=item["headers"], timeout=20
        )
        assert sent.status_code == 200, sent.text
    return str(body["upload_id"])


def queue(api: str, idp: FakeIdp, key: str, **body: str) -> httpx2.Response:
    return call(api, idp, "POST", "/runs", json=body, headers={"Idempotency-Key": key})


def unreachable_inputs(cache: Path) -> S3Inputs:
    """An inputs store whose endpoint refuses connections, as an S3 outage looks to the API."""
    endpoint = s3_server.closed_endpoint()
    return S3Inputs("bucket", s3_server.client_for(endpoint), cache)


def queue_upload(api: str, idp: FakeIdp, key: str, bundle: Bundle) -> httpx2.Response:
    """Upload the bundle and queue it, sending the upload id with the content hash it holds."""
    return queue(
        api,
        idp,
        key,
        upload_id=upload(api, idp, bundle),
        content_sha256=bundle.index().content_sha256,
    )
