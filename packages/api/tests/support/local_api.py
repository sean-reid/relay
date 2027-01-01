"""The real API over the file store, so a route's whole path runs without Docker.

Inputs are the S3 type the app requires with every call handed to the file store, which holds
the same inputs and answers the same questions.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import create_autospec

from fastapi import FastAPI
from idp_fixture import CLIENT_ID, FakeIdp

from api_server import RESOURCE, fixtures_listed, serve, silent
from relay_api.advice import Advisor
from relay_api.app import create_app
from relay_api.bearer import BearerAuth
from relay_api.deps import no_key
from relay_api.guard import REQUEST_SECONDS
from relay_api.nudge import Nudge, nothing
from relay_api.pass_chance import PassChance
from relay_domain.bundle import BRIEF_FILE
from relay_store.backend import Backend, file_backend
from relay_store.local import LocalStore, _read_index
from relay_store.s3 import S3Inputs
from relay_store.s3_uploads import Kept

DELEGATED = ("open_upload", "put", "abandon", "finalize", "index", "manifest", "input_file")


def _kept(store: LocalStore, content_sha256: str) -> Kept:
    return Kept(store.index(content_sha256), store.manifest(content_sha256))


def _accept(store: LocalStore, upload_id: str, keep: bool = False, declared: object = None) -> Kept:
    brief = (store._staging(upload_id) / "files" / BRIEF_FILE).read_bytes()
    sha = store.finalize(upload_id).content_sha256
    return Kept(store.index(sha), store.manifest(sha), brief)


def local_backend(root: Path) -> tuple[Backend, LocalStore]:
    backend = file_backend(root)
    store = backend.records
    assert isinstance(store, LocalStore)
    return backend, store


def local_app(
    backend: Backend,
    store: LocalStore,
    idp: FakeIdp,
    nudge: Nudge = nothing,
    advisor: Advisor | None = None,
    request_seconds: float = REQUEST_SECONDS,
    pass_chance: PassChance | None = None,
    answer_key: Callable[[], str | None] = no_key,
    repositories: Callable[[], frozenset[str] | None] | None = fixtures_listed,
) -> FastAPI:
    inputs = create_autospec(S3Inputs, instance=True)
    for name in DELEGATED:
        getattr(inputs, name).side_effect = getattr(store, name)
    inputs.input_file.side_effect = lambda sha, path, index=None: store.input_file(sha, path)
    inputs.declared.side_effect = lambda upload_id: _read_index(store._staging(upload_id))
    inputs.kept.side_effect = lambda sha: _kept(store, sha)
    inputs.accept.side_effect = lambda *args, **kwargs: _accept(store, *args, **kwargs)
    auth = BearerAuth(idp.issuer, (CLIENT_ID,), RESOURCE, clock=lambda: idp.clock.seconds)
    return create_app(
        backend.records,
        inputs,
        backend.evidence,
        backend.control,
        backend.lifecycle,
        backend.notes,
        auth,
        "test",
        nudge=nudge,
        advisor=advisor,
        pass_chance=pass_chance,
        request_seconds=request_seconds,
        log_line=silent,
        bundles=backend.bundles,
        answer_key=answer_key,
        repositories=repositories,
    )


@contextmanager
def local_api(
    root: Path,
    idp: FakeIdp,
    nudge: Nudge = nothing,
    advisor: Advisor | None = None,
    request_seconds: float = REQUEST_SECONDS,
    pass_chance: PassChance | None = None,
    repositories: Callable[[], frozenset[str] | None] | None = fixtures_listed,
) -> Iterator[tuple[str, Backend, LocalStore]]:
    backend, store = local_backend(root)
    app = local_app(
        backend,
        store,
        idp,
        nudge,
        advisor,
        request_seconds,
        pass_chance,
        repositories=repositories,
    )
    with serve(app) as url:
        yield url, backend, store


def counting() -> tuple[Nudge, list[int]]:
    calls: list[int] = []
    return lambda: calls.append(1), calls
