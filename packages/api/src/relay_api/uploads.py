"""Presigned uploads and the run they become."""

from datetime import UTC, datetime
from typing import Annotated, Any, Self

from fastapi import APIRouter, Header, Response
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError, model_validator

from relay_api.deps import Owner, Stores
from relay_api.errors import ApiError
from relay_domain.base import Contract
from relay_domain.bundle import BundleIndex
from relay_domain.events import Actor, ActorKind
from relay_domain.identifiers import RelativePath, Sha256
from relay_domain.runs import IdempotencyKey
from relay_store.errors import TooLargeError
from relay_store.presign import MAX_PUT_BYTES

URL_SECONDS = 900
router = APIRouter()
_KEY = TypeAdapter(IdempotencyKey)


class UploadRequest(Contract):
    index: BundleIndex


class UrlsRequest(Contract):
    paths: list[RelativePath]


class RunRequest(Contract):
    upload_id: str | None = None
    content_sha256: Sha256 | None = None

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if (self.upload_id is None) == (self.content_sha256 is None):
            raise ValueError("give an upload id or a content hash, not both or neither")
        return self


def _urls(stores: Stores, upload_id: str, paths: list[str]) -> list[dict[str, Any]]:
    files = []
    for path in paths:
        signed = stores.inputs.presign_put(upload_id, path, URL_SECONDS)
        files.append(
            {
                "path": path,
                "url": signed.url,
                "headers": signed.headers,
                "expires_at": signed.expires_at.isoformat().replace("+00:00", "Z"),
            }
        )
    return files


@router.post("/uploads", status_code=201)
def open_upload(body: UploadRequest, stores: Stores) -> dict[str, Any]:
    if any(entry.size > MAX_PUT_BYTES for entry in body.index.files):
        raise TooLargeError("a file is larger than a single upload can carry")
    upload_id = stores.inputs.open_upload(body.index)
    return {
        "upload_id": upload_id,
        "files": _urls(stores, upload_id, [entry.path for entry in body.index.files]),
    }


@router.post("/uploads/{upload_id}/urls")
def fresh_urls(upload_id: str, body: UrlsRequest, stores: Stores) -> dict[str, Any]:
    return {"files": _urls(stores, upload_id, body.paths)}


@router.delete("/uploads/{upload_id}", status_code=204)
def drop_upload(upload_id: str, stores: Stores) -> Response:
    stores.inputs.abandon(upload_id)
    return Response(status_code=204)


@router.post("/runs")
def queue_run(
    body: RunRequest,
    stores: Stores,
    owner: Owner,
    key: Annotated[str, Header(alias="Idempotency-Key")],
) -> JSONResponse:
    try:
        _KEY.validate_python(key)
    except ValidationError:
        raise ApiError(
            400, "malformed_request", "The Idempotency-Key is 1 to 255 printable characters."
        ) from None
    actor = Actor(kind=ActorKind.OWNER, id=owner.subject)
    if body.upload_id is not None:
        index = stores.inputs.finalize(body.upload_id)
        try:
            queued = stores.records.submit(
                index,
                stores.inputs.manifest(index.content_sha256),
                key,
                actor,
                datetime.now(UTC),
            )
        finally:
            stores.inputs.abandon(body.upload_id)
    else:
        assert body.content_sha256 is not None
        index = stores.inputs.index(body.content_sha256)
        queued = stores.records.submit(
            index, stores.inputs.manifest(index.content_sha256), key, actor, datetime.now(UTC)
        )
    payload = {"run": queued.run.model_dump(mode="json"), "created": queued.created}
    return JSONResponse(payload, 201 if queued.created else 200)
