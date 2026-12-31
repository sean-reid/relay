"""Presigned uploads and the run they become."""

import json
import logging
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Header, Response
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError

from relay_api.advice import MIN_REMAINING_SECONDS, WRITE_SECONDS, BriefError, no_advice
from relay_api.deps import Owner, Stores
from relay_api.errors import ApiError
from relay_domain.advice import AdviceRecord, NoAdvice
from relay_domain.base import Contract
from relay_domain.bundle import BRIEF_FILE, BundleIndex
from relay_domain.events import Actor, ActorKind
from relay_domain.identifiers import RelativePath, Sha256
from relay_domain.manifest import RunManifest
from relay_domain.runs import IdempotencyKey, RunRecord
from relay_routing.wording import MAX_BRIEF_BYTES
from relay_store.budget import remaining, request_budget
from relay_store.carry import problems as carry_problems
from relay_store.errors import (
    IdempotencyConflictError,
    StoreError,
    TooLargeError,
    UnknownUploadError,
    UploadError,
)
from relay_store.presign import MAX_PUT_BYTES, Presigned
from relay_store.records import Submission
from relay_store.s3_uploads import Kept

LOG = logging.getLogger("relay_api")
URL_SECONDS = 900
MAX_FILES = 1000
MAX_PATH_CHARS = 300
MAX_RESPONSE_BYTES = 5_000_000
ADVICE_ASKS = "advice:"
router = APIRouter()
_KEY = TypeAdapter(IdempotencyKey)


class UploadRequest(Contract):
    index: BundleIndex


class UrlsRequest(Contract):
    paths: list[RelativePath]


class RunRequest(Contract):
    """An upload to queue with the content hash it holds, or kept inputs by content hash."""

    upload_id: str | None = None
    content_sha256: Sha256


def file_entry(path: str, signed: Presigned) -> dict[str, Any]:
    return {
        "path": path,
        "url": signed.url,
        "headers": signed.headers,
        "expires_at": signed.expires_at.isoformat().replace("+00:00", "Z"),
    }


def _urls(stores: Stores, upload_id: str, paths: list[str]) -> list[dict[str, Any]]:
    signed = stores.inputs.presign_many(upload_id, paths, URL_SECONDS)
    files = [file_entry(path, item) for path, item in zip(paths, signed, strict=True)]
    if len(json.dumps(files)) > MAX_RESPONSE_BYTES:
        raise ApiError(413, "too_large", "The upload URLs would not fit in one response.")
    return files


def _too_many() -> ApiError:
    return ApiError(
        413, "too_large", f"A bundle may declare at most {MAX_FILES} files in one upload."
    )


def _long_path() -> ApiError:
    return ApiError(413, "too_large", f"A path may be at most {MAX_PATH_CHARS} characters.")


@router.post("/uploads", status_code=201)
def open_upload(body: UploadRequest, stores: Stores) -> dict[str, Any]:
    if len(body.index.files) > MAX_FILES:
        raise _too_many()
    if any(len(entry.path) > MAX_PATH_CHARS for entry in body.index.files):
        raise _long_path()
    if any(entry.size > MAX_PUT_BYTES for entry in body.index.files):
        raise TooLargeError("a file is larger than a single upload can carry")
    upload_id = stores.inputs.open_upload(body.index)
    return {
        "upload_id": upload_id,
        "files": _urls(stores, upload_id, [entry.path for entry in body.index.files]),
    }


@router.post("/uploads/{upload_id}/urls")
def fresh_urls(upload_id: str, body: UrlsRequest, stores: Stores) -> dict[str, Any]:
    if len(body.paths) > MAX_FILES:
        raise _too_many()
    if any(len(path) > MAX_PATH_CHARS for path in body.paths):
        raise _long_path()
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
    queued, kept = _submit(body, stores, owner, key)
    if queued.created and kept is not None:
        stores.nudge()
        _advise(stores, queued.run, kept, owner.subject)
    return _answer(queued)


def _advise(stores: Stores, run: RunRecord, kept: Kept, owner: str) -> None:
    """Ask for and store the run's routing advice, on top of the submit: at most 4 s to ask and
    2 s to store, and only while the request has 6 s of its budget left. The worker is already
    nudged, and whatever happens here, the submit goes on."""
    advisor = stores.advisor
    if advisor is None:
        return
    try:
        left = remaining()
        if left is not None and left < MIN_REMAINING_SECONDS:
            LOG.info("no routing advice for %s: the request has %.1f s left", run.run_id, left)
            if advisor.refusal(run.repository) is None:
                _keep(stores, no_advice(run.run_id, NoAdvice.NO_TIME))
            return
        day = _now().date().isoformat()

        def take() -> bool:
            key = f"{ADVICE_ASKS}{owner}"
            return stores.records.take_ask(key, day, advisor.daily_limit) is not None

        _keep(
            stores,
            advisor.advise(
                run.run_id, run.repository, lambda: _inputs(stores, run, kept), take=take
            ),
        )
    except Exception as error:
        LOG.warning("could not store routing advice for %s: %s", run.run_id, type(error).__name__)


def _keep(stores: Stores, record: AdviceRecord) -> None:
    left = remaining()
    seconds = WRITE_SECONDS if left is None else min(WRITE_SECONDS, left)
    if seconds > 0:
        with request_budget(seconds):
            stores.records.save_advice(record)


def _inputs(stores: Stores, run: RunRecord, kept: Kept) -> tuple[RunManifest, bytes]:
    manifest = kept.manifest
    if manifest.brief != BRIEF_FILE:
        raise BriefError
    if kept.brief is not None:
        return manifest, kept.brief[:MAX_BRIEF_BYTES]
    try:
        path = stores.inputs.input_file(run.input_revision, BRIEF_FILE, kept.index)
        with path.open("rb") as brief:
            return manifest, brief.read(MAX_BRIEF_BYTES)
    except (OSError, StoreError) as error:
        raise BriefError from error


def _submit(
    body: RunRequest, stores: Stores, owner: Owner, key: str
) -> tuple[Submission, Kept | None]:
    """The submission, and the verified inputs behind it unless it is a repeat."""
    try:
        _KEY.validate_python(key)
    except ValidationError:
        raise ApiError(
            400, "malformed_request", "The Idempotency-Key is 1 to 255 printable characters."
        ) from None
    actor = Actor(kind=ActorKind.OWNER, id=owner.subject)
    sha = body.content_sha256
    if body.upload_id is None:
        kept = stores.inputs.kept(sha)
        _require_carry(stores, kept)
        return stores.records.submit(kept.index, kept.manifest, key, actor, _now()), kept
    try:
        declared = stores.inputs.declared(body.upload_id)
        if declared.content_sha256 != sha:
            raise ApiError(
                400, "malformed_request", "The upload holds other contents than content_sha256."
            )
        kept = stores.inputs.accept(body.upload_id, keep=True, declared=declared)
    except (UnknownUploadError, UploadError) as error:
        done = stores.records.existing(key, sha)
        if done is None:
            raise error from None
        return Submission(done, False), None
    try:
        _require_carry(stores, kept)
        queued = stores.records.submit(kept.index, kept.manifest, key, actor, _now())
    except (IdempotencyConflictError, UploadError):
        _drop(stores, body.upload_id)
        raise
    _drop(stores, body.upload_id)
    return queued, kept


def _require_carry(stores: Stores, kept: Kept) -> None:
    faults = carry_problems(stores.records, stores.inputs, kept.index, kept.manifest)
    if faults:
        raise UploadError(faults)


def _answer(queued: Submission) -> JSONResponse:
    payload = {"run": queued.run.model_dump(mode="json"), "created": queued.created}
    return JSONResponse(payload, 201 if queued.created else 200)


def _now() -> datetime:
    return datetime.now(UTC)


def _drop(stores: Stores, upload_id: str) -> None:
    """The run is queued, so a failure to clean up is the sweeper's to finish."""
    try:
        stores.inputs.abandon(upload_id)
    except StoreError as error:
        LOG.warning("could not remove an upload: %s", type(error).__name__)
