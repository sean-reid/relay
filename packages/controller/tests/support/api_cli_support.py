"""A real API over a store, and a shell set up to reach it, for the tests that drive agentctl."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from idp_fixture import CLIENT_ID, FakeIdp
from local_api import local_app

from api_server import make_app, serve
from relay_cli.auth import Tokens
from relay_cli.tokenstore import FileStore
from relay_store.backend import Backend
from relay_store.local import LocalStore


@contextmanager
def api_over(backend: Backend, idp: FakeIdp) -> Iterator[str]:
    records = backend.records
    served = (
        local_app(backend, records, idp)
        if isinstance(records, LocalStore)
        else make_app(backend, idp)
    )
    with serve(served) as url:
        yield url


def configure(
    monkeypatch: pytest.MonkeyPatch, idp: FakeIdp, url: str, auth: Path, token: str
) -> None:
    for name, value in (
        ("RELAY_API_URL", url),
        ("RELAY_AUTH_URL", idp.url),
        ("RELAY_AUTH_ISSUER", idp.issuer),
        ("RELAY_CLI_CLIENT_ID", CLIENT_ID),
        ("RELAY_AUTH_DIR", str(auth)),
    ):
        monkeypatch.setenv(name, value)
    tokens = Tokens(
        access_token=token,
        refresh_token=None,
        expires_at=time.time() + 3600,
        email="owner@example.com",
        sub="owner",
    )
    FileStore(auth).set(CLIENT_ID, tokens.dump())
